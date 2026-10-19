"""Static local import closure against Docker COPY destinations (no app imports).

Walks conditional/function imports too, since an image must support every branch
it ships. Third party distributions are outside this source-closure check.
"""
from __future__ import annotations

import ast
import fnmatch
import json
import shlex
from pathlib import Path, PurePosixPath

from .build_images import DOCKERFILES

ENTRYPOINTS = {'api': 'scr.main', 'gateway': 'scr.runner.gateway_app', 'retrieval': 'infrastructure.retrieval.server'}


def image_entrypoint(root, role):
    instructions = (root / DOCKERFILES[role]).read_text().splitlines()
    for line in reversed(instructions):
        if line.startswith(('CMD [', 'ENTRYPOINT [')):
            command = json.loads(line.split(' ', 1)[1])
            if command[0] == 'uvicorn':
                return command[1].split(':', 1)[0]
            if command[:2] == ['python', '-m']:
                return command[2]
            raise ValueError('unsupported image entrypoint')
    raise ValueError('missing image entrypoint')


def copy_set(root, dockerfile):
    copied = {}
    ignore = root / (dockerfile + '.dockerignore')
    if not ignore.exists():
        ignore = root / '.dockerignore'
    patterns = ignore.read_text().splitlines() if ignore.exists() else []

    def included(path):
        allowed = True
        for line in patterns:
            pattern = line.strip()
            if not pattern or pattern.startswith('#'):
                continue
            negate = pattern.startswith('!')
            pattern = pattern.removeprefix('!').rstrip('/')
            if any(fnmatch.fnmatch('/'.join(path.parts[:i]), pattern) for i in range(1, len(path.parts) + 1)):
                allowed = negate
        return allowed

    for line in (root / dockerfile).read_text().splitlines():
        if not line.startswith('COPY '):
            continue
        args = shlex.split(line)[1:]
        args = [arg for arg in args if not arg.startswith('--')]
        sources, destination = args[:-1], PurePosixPath(args[-1])
        for source in sources:
            for path in root.glob(source):
                files = path.rglob('*.py') if path.is_dir() else [path]
                for file in files:
                    relative = file.relative_to(root)
                    if file.suffix != '.py' or not included(relative):
                        continue
                    target = destination / file.relative_to(path) if path.is_dir() else destination / file.name if str(args[-1]).endswith('/') or len(sources) > 1 else destination
                    if target.is_relative_to('/app'):
                        copied[target.relative_to('/app').as_posix()] = relative.as_posix()
    return copied


def import_closure(root, entrypoint):
    pending, seen, required = [entrypoint], set(), set()

    def local(module):
        relative = module.replace('.', '/')
        for name in (relative + '.py', relative + '/__init__.py'):
            if (root / name).is_file():
                return name
        return None

    while pending:
        module = pending.pop()
        if module in seen:
            continue
        seen.add(module)
        file = local(module)
        if not file:
            continue
        required.add(file)
        parts = module.split('.')
        pending.extend('.'.join(parts[:i]) for i in range(1, len(parts)))
        package = parts if file.endswith('/__init__.py') else parts[:-1]
        for node in ast.walk(ast.parse((root / file).read_text(), filename=file)):
            if isinstance(node, ast.Import):
                pending.extend(alias.name for alias in node.names)
            elif isinstance(node, ast.ImportFrom):
                prefix = package[:len(package) - node.level + 1] if node.level else []
                base = '.'.join([*prefix, *([node.module] if node.module else [])])
                pending.append(base)
                pending.extend(base + '.' + alias.name for alias in node.names if alias.name != '*')
    return required


def missing_imports(root, role):
    copied = copy_set(root, DOCKERFILES[role])
    return sorted(name for name in import_closure(root, image_entrypoint(root, role)) if name not in copied)


def main():
    root = Path(__file__).resolve().parents[2]
    missing = {role: missing_imports(root, role) for role in ENTRYPOINTS}
    print(json.dumps(missing, sort_keys=True))
    if any(missing.values()):
        raise SystemExit(1)


if __name__ == '__main__':
    main()
