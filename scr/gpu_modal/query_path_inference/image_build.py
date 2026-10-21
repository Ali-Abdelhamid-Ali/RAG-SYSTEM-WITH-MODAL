"""Offline, closed generation build inputs; never upload a repository context."""
from __future__ import annotations

import hashlib
import json
import re
import shlex
import stat
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
PACKAGE = 'scr/gpu_modal/query_path_inference/'
DOCKERFILE = PACKAGE + 'Dockerfile'
REQUIREMENTS = PACKAGE + 'requirements-generation.txt'
# Deliberately independent of directory traversal and Dockerfile parsing.
# A new serving input requires review here AND an explicit Dockerfile COPY.
COPY_FILES = frozenset({
    'scr/gpu_modal/__init__.py', 'scr/gpu_modal/manifest.py',
    'scr/gpu_modal/shared/__init__.py', 'scr/gpu_modal/shared/model_files.py',
    'scr/gpu_modal/shared/server_process.py', REQUIREMENTS,
    *(PACKAGE + name for name in (
        '__init__.py', 'bootstrap_http.py', 'config.py', 'deployment.py',
        'execution_evidence.py', 'generation_http.py', 'http_server.py', 'image_build.py',
        'medmo_content_manifest.json', 'modal_server.py', 'model_contract.json',
        'providers.py', 'runtime.py', 'serving_metrics.py', 'snapshot_runtime.py', 'startup_timeline.py',
        'vision_contract.py', 'vision_wire_diagnostic.py')),
})
PIN_FIELDS = ('dockerfile_sha256', 'requirements_sha256', 'build_context_sha256')
CONTEXT_ENV = 'ASSISTANT_MODAL_BUILD_CONTEXT'
DOCKERFILE_ENV = 'ASSISTANT_MODAL_BUILD_DOCKERFILE'


def _read(root: Path, relative: str) -> tuple[bytes, int]:
    path = root / relative
    for part in (path, *path.parents):
        if part == root.parent:
            break
        if part.is_symlink():
            raise ValueError('build inputs must not contain symlinks')
    info = path.stat()
    if not stat.S_ISREG(info.st_mode):
        raise ValueError('build inputs must be regular files')
    return path.read_bytes(), stat.S_IMODE(info.st_mode)


def _recipe(raw: bytes) -> None:
    lines = raw.decode().splitlines()
    bases = [line for line in lines if line.startswith('FROM ')]
    if len(bases) != 1 or not re.fullmatch(r'FROM [^\s]+@sha256:[0-9a-f]{64}', bases[0]):
        raise ValueError('generation base image must be pinned by digest')
    copies = set()
    for line in lines:
        if line.startswith(('ADD ', 'ONBUILD ')):
            raise ValueError('unapproved generation build instruction')
        if line.startswith('COPY '):
            words = shlex.split(line)[1:]
            copies.update(word for word in words[:-1] if not word.startswith('--'))
    if copies != COPY_FILES:
        raise ValueError('Dockerfile COPY inputs differ from the reviewed allowlist')


def _context_digest(root: Path) -> str:
    records = []
    for relative in sorted(COPY_FILES):
        raw, mode = _read(root, relative)
        records.append({'path': relative, 'mode': mode, 'sha256': hashlib.sha256(raw).hexdigest()})
    return hashlib.sha256(json.dumps(records, sort_keys=True, separators=(',', ':')).encode()).hexdigest()


def image_pins(root: Path = ROOT) -> dict[str, str]:
    recipe, _ = _read(root, DOCKERFILE)
    _recipe(recipe)
    requirements, _ = _read(root, REQUIREMENTS)
    return dict(zip(PIN_FIELDS, (hashlib.sha256(recipe).hexdigest(),
        hashlib.sha256(requirements).hexdigest(), _context_digest(root)), strict=True))


def verify_context(manifest, context: Path, dockerfile: Path) -> None:
    """Check the actual upload set and staged recipe immediately before SDK use."""
    expected = set(COPY_FILES)
    expected.update(parent.as_posix() for name in COPY_FILES for parent in Path(name).parents if parent != Path('.'))
    actual = {p.relative_to(context).as_posix() for p in context.rglob('*')}
    if actual != expected or any(p.is_symlink() for p in context.rglob('*')):
        raise ValueError('staged build context contains missing or extra inputs')
    if dockerfile.is_symlink():
        raise ValueError('staged Dockerfile must not be a symlink')
    recipe = dockerfile.read_bytes()
    _recipe(recipe)
    pins = (hashlib.sha256(recipe).hexdigest(), hashlib.sha256(_read(context, REQUIREMENTS)[0]).hexdigest(),
            _context_digest(context))
    if pins != tuple(getattr(manifest, field) for field in PIN_FIELDS):
        raise ValueError('Modal build pins mismatch; review source and run pin-image before deployment')


def stage_context(manifest, destination: Path, root: Path = ROOT) -> tuple[Path, Path]:
    """Fresh context of COPY files only; Dockerfile is a separate build control."""
    context = destination / 'context'
    context.mkdir()  # refuse reuse, even if empty
    for relative in sorted(COPY_FILES):
        raw, mode = _read(root, relative)
        target = context / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(raw)
        target.chmod(mode)
    dockerfile = destination / 'Dockerfile'
    dockerfile.write_bytes(_read(root, DOCKERFILE)[0])
    verify_context(manifest, context, dockerfile)
    return context, dockerfile
