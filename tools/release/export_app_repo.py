#!/usr/bin/env python3
"""Export a physical Press app offline; default source is the frozen HEAD commit.

--worktree is for development review only. Releases must use --ref <commit>.
The tree hash covers path, normalized mode, size and digest of every file except
SOURCE-REVISION (which contains that hash). No timestamps or host paths enter it.
The extensionless metadata avoids the installed Press Agent rule that every
changed .json file triggers migration.
"""
from __future__ import annotations

import argparse
import hashlib
import io
import json
import os
import re
import shutil
import subprocess
import tarfile
import tempfile
import tomllib
import zipfile
from pathlib import Path, PurePosixPath

ROOT = Path(__file__).resolve().parents[2]
SDK = 'raven_service_auth-0.2.1-py3-none-any.whl'
SDK_SHA256 = '205d31a1467332418666ae4d165a44981bbe8c083b2ea841e7026bf7d7461d1a'
BENCH_PINS = {'openai': '3.35.1', 'starlette': '1.9.0', 'http-message-signatures': '2.0.1'}
PROVENANCE = 'SOURCE-REVISION'
LEGACY_PROVENANCE = PROVENANCE + '.json'
LEGACY_POLICY_ENV = 'RAVEN_ALLOW_LEGACY_PROVENANCE'
SECRET_PATTERNS = (
    rb'-----BEGIN (?:RSA |EC |OPENSSH |DSA )?PRIVATE KEY-----',
    rb'\b(?:AKIA|ASIA)[A-Z0-9]{16}\b',
    rb'\b(?:gh[pousr]_[A-Za-z0-9]{36,}|github_pat_[A-Za-z0-9_]{60,})\b',
    rb'''(?im)^\s*["']?(?:password|api_key|secret_key|client_secret|access_token)["']?\s*[:=]\s*["']([^\s"']{24,})["']''',
)
IGNORED = {'__pycache__', '.pytest_cache', '.ruff_cache', 'build', 'dist'}
METADATA = {'pyproject.toml', 'MANIFEST.in', 'README.md', 'THIRD_PARTY_NOTICES.md', 'LICENSE', 'LICENSE.txt', 'LICENSE.md'}
PATCH_SECTIONS = ('pre_model_sync', 'post_model_sync')


def provenance_name(names, *, allow_legacy: bool | None = None) -> str:
    """Select exactly one metadata file; an operator flips legacy off after deploy.

    The environment policy applies equally to directory, archive and Git readers.
    Never infer the flip from the untrusted artifact being verified.
    """
    if allow_legacy is None:
        policy = os.environ.get(LEGACY_POLICY_ENV, '1')
        if policy not in {'0', '1'}:
            raise ValueError('invalid legacy provenance policy; expected 0 or 1')
        allow_legacy = policy == '1'
    present = set(names) & {PROVENANCE, LEGACY_PROVENANCE}
    if len(present) != 1:
        raise ValueError('exactly one provenance metadata file required')
    name = present.pop()
    if name == LEGACY_PROVENANCE and not allow_legacy:
        raise ValueError('legacy JSON provenance refused by post-deploy policy')
    return name


def provenance_path(root: Path) -> Path:
    return root / provenance_name(path.name for path in root.iterdir())


def canonical(value: object) -> bytes:
    return (json.dumps(value, sort_keys=True, indent=2, ensure_ascii=False) + '\n').encode()


def digest(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def file_digest(path: Path) -> str:
    with path.open('rb') as source:
        return hashlib.file_digest(source, 'sha256').hexdigest()


def git(repo: Path, *args: str) -> str:
    return subprocess.check_output(['git', '-C', str(repo), *args], text=True).strip()


def safe_path(name: str) -> None:
    path = PurePosixPath(name)
    if path.is_absolute() or '..' in path.parts or '\\' in name or not path.parts:
        raise ValueError('unsafe export path')
    if any(p in {'scr', 'infrastructure', '.git', 'secrets'} or p.startswith('.env') for p in path.parts):
        raise ValueError(f'forbidden export path: {name}')
    if path.suffix.lower() in {'.pem', '.key', '.p12', '.pfx'}:
        raise ValueError(f'credential file refused: {name}')


def scan(name: str, raw: bytes) -> None:
    safe_path(name)
    if any(re.search(pattern, raw) for pattern in SECRET_PATTERNS):
        raise ValueError(f'potential secret refused: {name}')
    if name.endswith('.whl'):
        with zipfile.ZipFile(io.BytesIO(raw)) as wheel:
            for entry in wheel.infolist():
                safe_path(entry.filename)
                if (entry.external_attr >> 16) & 0o170000 == 0o120000:
                    raise ValueError('wheel symlink refused')
                if not entry.is_dir():
                    scan(entry.filename, wheel.read(entry))


def parse_frappe_patches(raw: bytes) -> dict[str, list[str]]:
    """Parse the Frappe 14+ (production: 16) ``patches.txt`` format fail-closed.

    Frappe strips blank/comment lines, uses a bracketed section header to set
    the current patch type, and assigns each remaining line to that type.  Do
    not export a file that would leave a patch outside a section: Press runs
    migrations from the exported checkout, not from a bench-local patch.
    """
    try:
        lines = raw.decode('utf-8').splitlines()
    except UnicodeDecodeError as error:
        raise ValueError('patches.txt must be UTF-8') from error
    parsed: dict[str, list[str]] = {}
    current: str | None = None
    for number, raw_line in enumerate(lines, start=1):
        line = raw_line.strip()
        if not line or line.startswith('#'):
            continue
        if line.startswith('[') and line.endswith(']'):
            section = line[1:-1]
            if section not in PATCH_SECTIONS:
                raise ValueError(f'patches.txt line {number}: unknown Frappe patch section')
            if section in parsed:
                raise ValueError(f'patches.txt line {number}: duplicate Frappe patch section')
            parsed[section] = []
            current = section
            continue
        if current is None:
            raise ValueError(f'patches.txt line {number}: patch is outside a Frappe patch section')
        parsed[current].append(line)
    if tuple(parsed) != PATCH_SECTIONS:
        raise ValueError('patches.txt must contain [pre_model_sync] then [post_model_sync]')
    return parsed


def selected(name: str) -> str | None:
    parts = PurePosixPath(name).parts
    if any(p in IGNORED or p.endswith('.egg-info') for p in parts) or name.endswith(('.pyc', '.pyo')):
        return None
    if name.startswith('contracts/assistant_v2/'):
        return name
    if not name.startswith('bridge/'):
        return None
    relative = name.removeprefix('bridge/')
    if relative in METADATA or ('/' not in relative and (relative.endswith('.md') or re.fullmatch(r'[a-z][a-z_-]*\.json', relative))) or relative.startswith(('raven_chat_bridge/', 'deploy/', 'contracts/', 'tests/')) or relative == f'vendor/{SDK}':
        return relative
    return None


def source_files(repo: Path, ref: str, worktree: bool) -> tuple[str, str, dict[str, tuple[int, bytes]]]:
    commit = git(repo, 'rev-parse', '--verify', f'{ref}^{{commit}}')
    tree = git(repo, 'rev-parse', f'{commit}:bridge')
    files = {}
    if worktree:
        for base in (repo / 'bridge', repo / 'contracts/assistant_v2'):
            if base.is_symlink():
                raise ValueError('source symlink refused')
            for path in sorted(base.rglob('*')):
                name = path.relative_to(repo).as_posix()
                target = selected(name)
                if target is None:
                    continue
                if path.is_symlink():
                    raise ValueError(f'source symlink refused: {name}')
                if path.is_file():
                    files[target] = (0o755 if path.stat().st_mode & 0o111 else 0o644, path.read_bytes())
    else:
        raw = subprocess.check_output(['git', '-C', str(repo), 'archive', '--format=tar', commit, 'bridge'])
        # contracts/assistant_v2 is an optional WP1 input on older revisions.
        if git(repo, 'ls-tree', commit, '--', 'contracts/assistant_v2'):
            raw_contracts = subprocess.check_output(['git', '-C', str(repo), 'archive', '--format=tar', commit, 'contracts/assistant_v2'])
        else:
            raw_contracts = b''
        for archive in (raw, raw_contracts):
            if not archive:
                continue
            with tarfile.open(fileobj=io.BytesIO(archive)) as tar:
                for member in tar:
                    target = selected(member.name)
                    if target is None or member.isdir():
                        continue
                    if not member.isfile():
                        raise ValueError(f'source link or special file refused: {member.name}')
                    files[target] = (0o755 if member.mode & 0o111 else 0o644, tar.extractfile(member).read())
    return commit, tree, files


def app_pyproject(raw: bytes) -> bytes:
    project = tomllib.loads(raw.decode())['project']
    dependencies = project['dependencies']
    if not any(f'{SDK}#sha256={SDK_SHA256}' in dep for dep in dependencies):
        raise ValueError('app metadata must pin the reviewed vendored SDK wheel')
    for name, version in BENCH_PINS.items():
        matches = [dep for dep in dependencies if re.match(rf'{name}\b', dep, re.IGNORECASE)]
        if matches != [f'{name}=={version}']:
            raise ValueError(f'app metadata must preserve the reviewed bench pin: {name}')
    # Explicit discovery avoids accidental namespace packages for tests/vendor/deploy.
    text = f'''[build-system]
requires = ["setuptools>=68"]
build-backend = "setuptools.build_meta"

[project]
name = "raven_chat_bridge"
version = {json.dumps(project['version'])}
description = "University Frappe/Raven assistant bridge"
requires-python = ">=3.12"
dependencies = {json.dumps(dependencies, indent=2)}

[tool.bench]
app_name = "raven_chat_bridge"
frappe-dependencies = {{ frappe = ">=16.34.0,<17" }}

[tool.setuptools]
include-package-data = true

[tool.setuptools.packages.find]
where = ["."]
include = ["raven_chat_bridge", "raven_chat_bridge.*", "contracts.assistant_v2", "contracts.assistant_v2.*"]

[tool.setuptools.package-data]
raven_chat_bridge = ["**/*.txt", "**/*.json", "public/**/*"]
'''
    return text.encode()


def sbom(dependencies: list[str]) -> bytes:
    components = []
    for dep in sorted(dependencies):
        name = re.split(r'[<>=!~ @\[]', dep, maxsplit=1)[0]
        item = {'type': 'library', 'name': name, 'properties': [{'name': 'declared-requirement', 'value': dep}]}
        if name == 'raven-service-auth':
            item.update(version='0.2.1', hashes=[{'alg': 'SHA-256', 'content': SDK_SHA256}])
        elif match := re.fullmatch(r'[^=]+==([\w.+-]+)', dep):
            item['version'] = match[1]
        components.append(item)
    return canonical({'bomFormat': 'CycloneDX', 'specVersion': '1.5', 'version': 1,
                      'metadata': {'properties': [{'name': 'scope', 'value': 'Direct app requirements only; ranges unresolved offline; not a transitive lockfile.'}]},
                      'components': components})


def inventory(root: Path) -> list[dict]:
    entries = []
    for path in sorted(root.rglob('*')):
        name = path.relative_to(root).as_posix()
        safe_path(name)
        if path.is_symlink():
            raise ValueError(f'export symlink refused: {name}')
        if path.is_dir():
            continue
        if not path.is_file():
            raise ValueError(f'export special file refused: {name}')
        raw = path.read_bytes()
        scan(name, raw)
        if name not in {PROVENANCE, LEGACY_PROVENANCE}:
            entries.append({'path': name, 'mode': f'{path.stat().st_mode & 0o777:04o}', 'bytes': len(raw), 'sha256': digest(raw)})
    return entries


def verify_export(root: Path) -> dict:
    if root.is_symlink():
        raise ValueError('export root symlink refused')
    entries = inventory(root)
    revision = json.loads(provenance_path(root).read_text())
    if revision.get('schema') != 'raven-app-source/1' or not re.fullmatch(r'[0-9a-f]{40}', revision.get('monorepo_commit', '')):
        raise ValueError('invalid source revision')
    if entries != revision['files'] or digest(canonical(entries)) != revision['tree_sha256']:
        raise ValueError('export file digests/tree hash mismatch')
    required = {'pyproject.toml', 'MANIFEST.in', 'raven_chat_bridge/hooks.py', 'raven_chat_bridge/modules.txt',
                'raven_chat_bridge/patches.txt', f'vendor/{SDK}', 'SBOM.cdx.json'}
    names = {e['path'] for e in entries}
    if not required <= names or not all(any(n.startswith(prefix) for n in names) for prefix in ('deploy/', 'contracts/', 'tests/', 'raven_chat_bridge/public/')):
        raise ValueError('incomplete app export')
    project = tomllib.loads((root / 'pyproject.toml').read_text())
    if project['project']['name'] != 'raven_chat_bridge' or project['tool']['bench']['app_name'] != 'raven_chat_bridge':
        raise ValueError('invalid app identity')
    if digest((root / 'vendor' / SDK).read_bytes()) != SDK_SHA256:
        raise ValueError('vendored SDK digest mismatch')
    parse_frappe_patches((root / 'raven_chat_bridge' / 'patches.txt').read_bytes())
    return revision


def export_app(repo: Path, out: Path, ref: str = 'HEAD', *, worktree: bool = False) -> dict:
    repo = repo.resolve()
    if out.exists() or out.is_symlink():
        raise ValueError('output already exists; never overwritten')
    # Do not let an export become part of its own inputs.
    resolved = out.resolve()
    if any(resolved.is_relative_to(repo / p) for p in ('bridge', 'contracts')):
        raise ValueError('output cannot be inside export inputs')
    commit, source_tree, files = source_files(repo, ref, worktree)
    parse_frappe_patches(files['raven_chat_bridge/patches.txt'][1])
    files['pyproject.toml'] = (0o644, app_pyproject(files['pyproject.toml'][1]))
    dependencies = tomllib.loads(files['pyproject.toml'][1].decode())['project']['dependencies']
    files['SBOM.cdx.json'] = (0o644, sbom(dependencies))
    for name in ('endpoint_contracts.json', 'module_boundaries.json'):
        if name in files:
            files['contracts/' + name] = files[name]
    # Extend the canonical manifest for the generated release metadata.
    mode, template = files['MANIFEST.in']
    files['MANIFEST.in'] = (mode, template + f'\ninclude {PROVENANCE} SBOM.cdx.json\nrecursive-include contracts *.json *.md *.py *.yaml *.yml\n'.encode())
    out.parent.mkdir(parents=True, exist_ok=True)
    stage = Path(tempfile.mkdtemp(prefix='.raven-app-', dir=out.parent))
    try:
        for name, (mode, raw) in sorted(files.items()):
            scan(name, raw)
            path = stage / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(raw)
            path.chmod(mode)
        entries = inventory(stage)
        revision = {'schema': 'raven-app-source/1', 'monorepo_commit': commit, 'bridge_git_tree': source_tree,
                    'source_mode': 'worktree-review' if worktree else 'git',
                    'tree_sha256': digest(canonical(entries)), 'files': entries}
        (stage / PROVENANCE).write_bytes(canonical(revision))
        epoch = int(git(repo, 'show', '-s', '--format=%ct', commit))
        for path in [*stage.rglob('*'), stage]:
            if path.is_dir():
                path.chmod(0o755)
            else:
                path.chmod(int(next((e['mode'] for e in entries if e['path'] == path.relative_to(stage).as_posix()), '0644'), 8))
            os.utime(path, (epoch, epoch))
        verify_export(stage)
        stage.rename(out)
        return revision
    finally:
        if stage.exists():
            shutil.rmtree(stage)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--repo', type=Path, default=ROOT)
    parser.add_argument('--ref', default='HEAD')
    parser.add_argument('--worktree', action='store_true', help='review uncommitted app changes; never publish this mode')
    parser.add_argument('--out', type=Path, required=True)
    parser.add_argument('--verify', action='store_true', help='verify an existing export instead of creating it')
    args = parser.parse_args()
    try:
        revision = verify_export(args.out) if args.verify else export_app(args.repo, args.out, args.ref, worktree=args.worktree)
    except (ValueError, KeyError, OSError, subprocess.CalledProcessError, zipfile.BadZipFile) as error:
        parser.exit(1, f'export refused: {error}\n')
    print(revision['tree_sha256'])


if __name__ == '__main__':
    main()
