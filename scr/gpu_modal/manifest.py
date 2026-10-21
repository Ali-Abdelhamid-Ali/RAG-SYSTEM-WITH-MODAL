"""Single reviewed deployment policy. Reading it never contacts Modal."""
from __future__ import annotations

import hashlib
import json
import os
import re
import tomllib
from dataclasses import asdict, dataclass, field
from pathlib import Path

DEFAULT_MANIFEST = Path(__file__).resolve().parents[2] / 'infrastructure/modal/manifest.toml'
CONTENT_MANIFEST = Path(__file__).with_name('query_path_inference') / 'medmo_content_manifest.json'
FP8_GPUS = frozenset({'L4', 'L40S'})

PUBLIC_REGISTRIES = frozenset({'docker.io', 'public.ecr.aws', 'nvcr.io'})


def validate_modal_url(value: str, *, workspace: str, routing_region: str,
                       app_name: str = '', server_class: str = '') -> None:
    """Accept canonical workspace origins without normalizing SDK metadata.

    Server direct origins bind the approved routing region. For the reviewed
    Server deployments the label is app-name + lowercased Server name (observed
    with SDK 1.6.2); legacy modal.run labels remain SDK-resolved, not guessed.
    Retrieval callers without a Server identity still bind workspace and region.
    Compute placement is separately approved; it need not equal routing.
    """
    label = r'[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?'
    if not isinstance(value, str) or not re.fullmatch(label, workspace) or not re.fullmatch(label, routing_region):
        raise ValueError('Modal URL must belong to the approved university workspace and routing region')
    match = re.fullmatch(r'https://' + re.escape(workspace) + r'--(' + label + r')'
                         + r'(?:\.modal\.run|\.(' + label + r')\.modal\.direct)', value)
    if (not match or len(workspace + '--' + match[1]) > 63
            or (match[2] is not None and (match[2] != routing_region
                or (app_name and server_class and match[1] != app_name + '-' + server_class.lower())))):
        raise ValueError('Modal URL must belong to the approved university workspace and routing region')


@dataclass(frozen=True)
class DeploymentManifest:
    app_name: str
    server_class: str
    model_id: str
    legacy_model_id: str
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
    verify_medmo_content: bool
    content_manifest_sha256: str
    tokenizer_sha256: str
    compute_region: str
    routing_region: str
    workspace: str
    modal_url: str
    approved_data_classes: list[str]
    approval_version: str
    deployment_id: str
    policy_version: str
    policy_digest: str
    image_digest: str
    image_ref: str
    template_digest: str
    profile: str = 'production'
    image_pull_secret: str = ''
    image_source: str = 'modal_build'
    dockerfile_sha256: str = ''
    requirements_sha256: str = ''
    build_context_sha256: str = ''
    schedule_enabled: bool = False
    schedule_contract_file: str = ''
    schedule_contract_sha256: str = ''
    memory_snapshot: bool = False

    cold_start_policy: str = 'warm-floor'
    cold_start_approval_version: str = ''
    gpu_fallback: list[str] = field(default_factory=list)
    enable_memory_snapshot: bool = False
    enable_gpu_snapshot: bool = False
    snapshot_policy_version: str = ''

    def validate(self) -> None:
        integer_fields = ('min_containers', 'max_containers', 'buffer_containers', 'target_concurrency',
                          'max_concurrency', 'scaledown_window', 'startup_timeout', 'request_timeout', 'request_bytes')
        if any(type(getattr(self, name)) is not int for name in integer_fields):
            raise ValueError('deployment limits must be integers')
        if any(not isinstance(value, str) for name, value in vars(self).items()
               if name not in {*integer_fields, 'verify_medmo_content', 'approved_data_classes', 'schedule_enabled',
                               'memory_snapshot', 'gpu_fallback', 'enable_memory_snapshot', 'enable_gpu_snapshot'}):
            raise ValueError('deployment identities and digests must be strings')
        if type(self.memory_snapshot) is not bool:
            raise ValueError('memory_snapshot must be a boolean')
        if not isinstance(self.approved_data_classes, list) or any(not isinstance(c, str) for c in self.approved_data_classes):
            raise ValueError('approved cloud data classes must be a list of names')
        if self.image_source not in {'modal_build', 'registry'}:
            raise ValueError('image_source must be modal_build or registry')
        build_pins = (self.dockerfile_sha256, self.requirements_sha256, self.build_context_sha256)
        if self.image_source == 'modal_build':
            if self.image_ref or self.image_digest or self.image_pull_secret:
                raise ValueError('modal_build requires empty image_ref, image_digest and image_pull_secret')
            if any(pin and not re.fullmatch('[0-9a-f]{64}', pin) for pin in build_pins):
                raise ValueError('invalid Modal build SHA256 pin')
        elif any(build_pins):
            raise ValueError('registry requires empty Modal build pins')
        if self.image_pull_secret and not re.fullmatch('[A-Za-z0-9_.-]{1,253}', self.image_pull_secret):
            raise ValueError('image_pull_secret must be a Modal Secret name')
        if type(self.schedule_enabled) is not bool or (self.schedule_enabled and not self.schedule_contract_file):
            raise ValueError('schedule enablement requires a pinned service-hours contract')
        if bool(self.schedule_contract_file) != bool(self.schedule_contract_sha256) or (
                self.schedule_contract_sha256 and not re.fullmatch('[0-9a-f]{64}', self.schedule_contract_sha256)):
            raise ValueError('service-hours contract file and SHA256 must be paired')
        if (self.app_name, self.server_class, self.model_id, self.legacy_model_id, self.gpu) != (
            'university-assistant-generation-prod', 'Server', 'medmo-8b-fp8', 'medmo_8b_fp8', 'L4'
        ):
            raise ValueError('unapproved generation deployment identity')
        if self.cold_start_policy not in {'warm-floor', 'min0-snapshot-wake'}:
            raise ValueError('unknown cold_start_policy')
        on_demand = self.cold_start_policy == 'min0-snapshot-wake'
        if on_demand and not all(v.strip() for v in (self.approval_version, self.cold_start_approval_version)):
            raise ValueError('cold-start policy requires explicit approval versions')
        if not on_demand and self.cold_start_approval_version:
            raise ValueError('cold-start approval requires min0-snapshot-wake policy')
        if self.profile not in {'production', 'non-serving-test'}:
            raise ValueError('profile must be production or non-serving-test')
        allowed_min = (0,) if self.profile == 'non-serving-test' else ((0, 1) if on_demand else (1,))
        allowed_max = (1, 2, 4) if on_demand else (4,)
        if (self.min_containers not in allowed_min or self.max_containers not in allowed_max
                or self.min_containers > self.max_containers or self.buffer_containers != 0):
            raise ValueError('production requires min1/max4/buffer0 unless cold-start policy is explicitly approved')
        if (not isinstance(self.gpu_fallback, list)
                or any(not isinstance(gpu, str) or gpu not in FP8_GPUS for gpu in self.gpu_fallback)
                or len(set(self.gpu_fallback)) != len(self.gpu_fallback)
                or (self.gpu_fallback and self.gpu_fallback[0] != self.gpu)):
            raise ValueError('gpu_fallback must be a unique ordered FP8 GPU list starting with L4; T4/A10G refused')
        if self.gpu_fallback and not on_demand:
            raise ValueError('GPU fallback requires approved cold-start policy')
        if type(self.enable_memory_snapshot) is not bool or type(self.enable_gpu_snapshot) is not bool:
            raise ValueError('snapshot switches must be booleans')
        if self.enable_memory_snapshot != self.enable_gpu_snapshot:
            raise ValueError('GPU and memory snapshots must be approved together')
        if self.enable_memory_snapshot and (not on_demand or not self.snapshot_policy_version.strip()):
            raise ValueError('snapshots require approved cold-start and clean snapshot policy versions')
        if self.snapshot_policy_version and not self.enable_memory_snapshot:
            raise ValueError('snapshot policy requires enabled snapshot switches')
        if self.target_concurrency not in (1, 2, 4) or self.max_concurrency not in (1, 2, 4) or self.target_concurrency > self.max_concurrency:
            raise ValueError('generation concurrency must be 1, 2 or 4; target <= maximum')
        if not 1 <= self.request_bytes <= 256 * 1024 or not 2 <= self.scaledown_window <= 1200:
            raise ValueError('invalid bounded generation request/scaledown policy')
        if self.startup_timeout < 1 or self.request_timeout < 1 or self.verify_medmo_content is not True:
            raise ValueError('content verification and bounded timeouts are mandatory')
        for value in (self.content_manifest_sha256, self.tokenizer_sha256):
            if not re.fullmatch('[0-9a-f]{64}', value):
                raise ValueError('model and tokenizer digests must be pinned')
        raw = CONTENT_MANIFEST.read_bytes()
        if hashlib.sha256(raw).hexdigest() != self.content_manifest_sha256:
            raise ValueError('model content manifest digest mismatch')
        if json.loads(raw)['expected_files']['tokenizer.json']['sha256'] != self.tokenizer_sha256:
            raise ValueError('tokenizer digest mismatch')

    def require_ready(self, *, workspace: str | None = None) -> None:
        self.require_deployable(workspace=workspace)
        self.validate_modal_url(self.modal_url)

    def validate_modal_url(self, value: str) -> None:
        validate_modal_url(value, workspace=self.workspace, routing_region=self.routing_region,
                           app_name=self.app_name, server_class=self.server_class)

    def require_deployable(self, *, workspace: str | None = None) -> None:
        """Deployment-only approval: an unresolved URL cannot authorize serving."""
        self.validate()
        if not self.compute_region or not self.routing_region:
            raise ValueError('compute_region and routing_region must be explicitly set')
        if not re.fullmatch('[a-z0-9-]+', self.compute_region) or not re.fullmatch('[a-z0-9-]+', self.routing_region):
            raise ValueError('invalid deployment region')
        if not re.fullmatch('[a-z0-9-]+', self.workspace):
            raise ValueError('approved university workspace must be explicitly set')
        if self.modal_url:
            self.validate_modal_url(self.modal_url)
        if not self.approved_data_classes or not all(re.fullmatch('[A-Za-z0-9_.:-]+', c) for c in self.approved_data_classes):
            raise ValueError('approved cloud data classes must be explicitly set')
        if not self.approval_version or not self.deployment_id or not self.policy_version:
            raise ValueError('deployment and policy approval versions must be explicitly set')
        if not all(re.fullmatch('[0-9a-f]{64}', d) for d in (self.policy_digest, self.template_digest)):
            raise ValueError('approved template and policy digests must be explicitly set')
        if self.image_source == 'modal_build':
            if not all(re.fullmatch('[0-9a-f]{64}', pin) for pin in (
                    self.dockerfile_sha256, self.requirements_sha256, self.build_context_sha256)):
                raise ValueError('dockerfile_sha256, requirements_sha256 and build_context_sha256 must be pinned')
        else:
            if not re.fullmatch('[0-9a-f]{64}', self.image_digest):
                raise ValueError('approved image digest must be explicitly set')
            if not self.image_ref.endswith('@sha256:' + self.image_digest):
                raise ValueError('generation image must be content pinned')
            # Docker references without an explicit registry resolve to Docker Hub.
            first = self.image_ref.split('/', 1)[0]
            host = first if '/' in self.image_ref and ('.' in first or ':' in first or first == 'localhost') else 'docker.io'
            if host not in PUBLIC_REGISTRIES and not self.image_pull_secret:
                raise ValueError('image_pull_secret is required for registries outside the public allowlist')
        if workspace is not None and workspace != self.workspace:
            raise ValueError('active Modal account is not the approved university workspace')

    @property
    def runtime_image_digest(self) -> str:
        """Wire pin: registry digest or domain-separated identity of all build inputs.

        A Modal image object ID is runtime evidence, never an OCI digest.
        """
        if self.image_source == 'registry':
            return self.image_digest
        pins = [self.dockerfile_sha256, self.requirements_sha256, self.build_context_sha256]
        return hashlib.sha256(b'university-modal-build-v1\0' + json.dumps(pins, separators=(',', ':')).encode()).hexdigest()

    def plan(self) -> dict[str, object]:
        return {**asdict(self), 'transport': 'Server', 'unauthenticated': False,
                'persistent_prompt_cache': False, 'prompt_logging': False,
                'memory_snapshots': self.memory_snapshot or self.enable_memory_snapshot,
                'volumes': {'/weights/medmo': 'medmo-model'},
                'routes': ['/v1/chat/completions'], 'compute_region': self.compute_region,
                'routing_region': self.routing_region}


def load_manifest(path: Path | str | None = None, *, profile: str | None = None) -> DeploymentManifest:
    selected = Path(path or os.environ.get('ASSISTANT_MODAL_MANIFEST', DEFAULT_MANIFEST))
    try:
        values = tomllib.loads(selected.read_text())
    except (OSError, tomllib.TOMLDecodeError):
        raise ValueError('deployment manifest is missing or invalid') from None
    selected_profile = profile or os.environ.get('ASSISTANT_MODAL_PROFILE', 'production')
    if selected_profile == 'non-serving-test':
        values['min_containers'] = 0
    values['profile'] = selected_profile
    try:
        manifest = DeploymentManifest(**values)
        manifest.validate()
    except (TypeError, KeyError):
        raise ValueError('invalid deployment manifest fields') from None
    return manifest


def load_retrieval_manifest(path: Path | str | None = None) -> dict:
    """Read ADR V2-05 policy fields offline; retrieval_server validates them."""
    selected = Path(path or os.environ.get('ASSISTANT_MODAL_RETRIEVAL_MANIFEST',
                                          DEFAULT_MANIFEST.with_name('retrieval-manifest.toml')))
    try:
        return tomllib.loads(selected.read_text())
    except (OSError, tomllib.TOMLDecodeError):
        raise ValueError('retrieval deployment manifest is missing or invalid') from None
