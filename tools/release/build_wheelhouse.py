#!/usr/bin/env python3
"""Build or verify a hash-locked CPython 3.12 Linux x86_64 wheel bundle."""
import argparse
import hashlib
import re
import subprocess
import sys
import tempfile
from pathlib import Path

CPU_INDEX = 'https://download.pytorch.org/whl/cpu'
MANIFEST = 'MANIFEST.sha256'
OBSERVED = 'OBSERVED.sha256'


def canonical(name):
    return re.sub(r'[-_.]+', '-', name).lower()


def read_lock(path, allow_unhashed=False):
    """Accept only exact pins and SHA256 hashes; no includes, URLs or pip options."""
    requirements = {}
    content = path.read_text().replace('\\\n', ' ')
    for line in content.splitlines():
        line = line.split('#', 1)[0].strip()
        if not line:
            continue
        match = re.fullmatch(r'([A-Za-z0-9][A-Za-z0-9._-]*)==([A-Za-z0-9][A-Za-z0-9.!+_-]*)(.*)', line)
        if not match:
            raise ValueError('lock must contain only exact package pins and SHA256 hashes')
        name, version, suffix = match.groups()
        tokens = suffix.split()
        if any(not re.fullmatch(r'--hash=sha256:[0-9a-fA-F]{64}', token) for token in tokens):
            raise ValueError('invalid lock hash or unsupported requirement option')
        hashes = {token.split(':', 1)[1].lower() for token in tokens}
        if not hashes and not allow_unhashed:
            raise ValueError(f'{name}: missing SHA256 hashes; generate a reviewed hash lock first')
        key = canonical(name)
        if key in requirements:
            raise ValueError('duplicate package in lock')
        requirements[key] = (version, hashes)
    if not requirements:
        raise ValueError('empty lock')
    return requirements


def inventory(directory, requirements):
    if directory.is_symlink() or not directory.is_dir():
        raise ValueError('wheelhouse missing or unsafe; run tools/release/build_wheelhouse.py first')
    entries = []
    seen = set()
    for path in sorted(directory.iterdir()):
        if path.is_symlink() or not path.is_file():
            raise ValueError('wheelhouse must contain only regular files')
        if path.name in {MANIFEST, OBSERVED}:
            continue
        parts = path.name.split('-')
        if path.suffix != '.whl' or len(parts) not in {5, 6}:
            raise ValueError('unexpected non-wheel artifact')
        name, version = canonical(parts[0]), parts[1]
        if name not in requirements or version != requirements[name][0] or name in seen:
            raise ValueError('unexpected, duplicate or wrong-version wheel')
        python_tag, abi_tag, platform_tag = parts[-3], parts[-2], parts[-1][:-4]
        interpreters = python_tag.split('.')
        compatible_python = any(tag in {'py3', 'cp312'} or (
            abi_tag == 'abi3' and re.fullmatch(r'cp3[0-9]+', tag) and 2 <= int(tag[3:]) <= 12
        ) for tag in interpreters)
        if not compatible_python or abi_tag not in {'none', 'abi3', 'cp312'}:
            raise ValueError('wheel is incompatible with CPython 3.12')
        if not set(platform_tag.split('.')) & {'any', 'manylinux2014_x86_64', 'manylinux_2_17_x86_64'}:
            raise ValueError('wheel is incompatible with manylinux2014 x86_64')
        with path.open('rb') as source:
            digest = hashlib.file_digest(source, 'sha256').hexdigest()
        hashes = requirements[name][1]
        if hashes and digest not in hashes:
            raise ValueError(f'{name}: wheel SHA256 does not match lock')
        seen.add(name)
        entries.append(f'{digest}  {path.name}\n')
    if seen != set(requirements):
        raise ValueError('wheelhouse incomplete: missing locked packages')
    return ''.join(entries)


def verify(lock, directory, allow_unhashed=False):
    requirements = read_lock(lock, allow_unhashed)
    manifest = directory / MANIFEST
    if not manifest.is_file() or manifest.is_symlink():
        raise ValueError('wheelhouse MANIFEST.sha256 missing or unsafe; build the wheelhouse first')
    expected = inventory(directory, requirements)
    if manifest.read_text() != expected:
        raise ValueError('wheelhouse MANIFEST.sha256 mismatch')
    if any(not hashes for _, hashes in requirements.values()):
        sidecar = directory / OBSERVED
        if not sidecar.is_file() or sidecar.read_text() != expected:
            raise ValueError('unhashed wheelhouse requires matching OBSERVED.sha256')


def build(lock, directory, python_version='312', platforms=('manylinux2014_x86_64', 'manylinux_2_17_x86_64'), allow_unhashed=False):
    requirements = read_lock(lock, allow_unhashed)
    if directory.exists() or directory.is_symlink():
        raise ValueError('output already exists; use --verify-only or choose a new output directory')
    directory.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix='.wheelhouse-', dir=directory.parent) as temporary:
        staging = Path(temporary)
        wheels = staging / 'wheels'
        wheels.mkdir()
        unhashed = any(not hashes for _, hashes in requirements.values())
        pip_lock = lock.resolve()
        if unhashed:
            # pip automatically enables hash checking even for a partially hashed file.
            pip_lock = staging / 'unhashed.txt'
            pip_lock.write_text(''.join(f'{name}=={version}\n' for name, (version, _) in sorted(requirements.items())))
        command = [sys.executable, '-m', 'pip', '--isolated', 'download', '--only-binary=:all:', '--disable-pip-version-check',
                   '--dest', str(wheels), '--implementation', 'cp', '--python-version', python_version, '--abi', f'cp{python_version}',
                   '--index-url', 'https://pypi.org/simple', '--extra-index-url', CPU_INDEX]
        for platform in platforms:
            command.extend(['--platform', platform])
        if not unhashed:
            command.append('--require-hashes')
        command.extend(['-r', str(pip_lock)])
        # Do not echo pip output: URLs/configuration may contain sensitive values.
        subprocess.run(command, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        manifest = inventory(wheels, requirements)
        (wheels / MANIFEST).write_text(manifest)
        if unhashed:
            (wheels / OBSERVED).write_text(manifest)
        wheels.rename(directory)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--lock', type=Path, default=Path('infrastructure/retrieval/requirements-lock.txt'))
    parser.add_argument('--wheelhouse', type=Path, default=Path('infrastructure/retrieval/wheelhouse'))
    parser.add_argument('--python-version', choices=['312'], default='312')
    parser.add_argument('--platform', action='append', choices=['manylinux2014_x86_64', 'manylinux_2_17_x86_64'])
    parser.add_argument('--verify-only', action='store_true')
    parser.add_argument('--allow-unhashed', action='store_true')
    args = parser.parse_args(argv)
    if args.allow_unhashed:
        print('WARNING: --allow-unhashed: UNTRUSTED bootstrap hashes only; review OBSERVED.sha256 before release.', file=sys.stderr)
    try:
        if args.verify_only:
            verify(args.lock, args.wheelhouse, args.allow_unhashed)
        else:
            build(args.lock, args.wheelhouse, args.python_version, args.platform or ('manylinux2014_x86_64', 'manylinux_2_17_x86_64'), args.allow_unhashed)
    except (ValueError, OSError, subprocess.CalledProcessError) as error:
        message = str(error) if isinstance(error, ValueError) else 'wheelhouse I/O or pip download failed'
        print(f'wheelhouse refused: {message}', file=sys.stderr)
        return 1
    print('wheelhouse verified')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
