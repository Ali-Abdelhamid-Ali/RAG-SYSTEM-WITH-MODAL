#!/usr/bin/env python3
"""Fail-closed, offline diff gate for exported press-app/a0 commits.

This checks file eligibility, not Python/JS semantics or live bench readiness.
Always review contents and follow the staging/backup policy in README.md.
"""
from __future__ import annotations

import argparse
import hashlib
import re
import subprocess
import sys
from pathlib import Path, PurePosixPath

if __package__ in (None, ''):
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from tools.release.export_app_repo import PATCH_SECTIONS, canonical, parse_provenance, provenance_name  # noqa: E402 -- direct script bootstrap


def git(repo: Path, *args: str) -> bytes:
    return subprocess.check_output(['git', '-C', str(repo), *args], stderr=subprocess.DEVNULL)


def tree(repo: Path, commit: str) -> dict[str, tuple[str, str]]:
    result = {}
    for record in git(repo, 'ls-tree', '-rz', '--full-tree', commit).split(b'\0'):
        if record:
            header, name = record.split(b'\t', 1)
            mode, _kind, oid = header.decode('ascii').split()
            result[name.decode('utf-8')] = (mode, oid)
    return result


def verify_provenance(repo: Path, files: dict[str, tuple[str, str]]) -> dict[str, bytes]:
    """Bind metadata to every Git file without executing/importing candidate code."""
    metadata = provenance_name(files)
    if files[metadata][0] != '100644':
        raise ValueError('regular provenance metadata file required; bootstrap by regular deploy')
    # One batch process avoids one Git subprocess per exported file.
    names = sorted(files)
    oids = [files[name][1] for name in names]
    raw = subprocess.check_output(
        ['git', '-C', str(repo), 'cat-file', '--batch'],
        input=('\n'.join(oids) + '\n').encode(), stderr=subprocess.DEVNULL,
    )
    offset, contents = 0, {}
    for name in names:
        end = raw.index(b'\n', offset)
        _oid, kind, size = raw[offset:end].split()
        if kind != b'blob':
            raise ValueError('non-blob export entry')
        offset = end + 1
        contents[name] = raw[offset:offset + int(size)]
        offset += int(size) + 1
    revision = parse_provenance(contents[metadata], metadata)
    entries = []
    for name in names:
        if name == metadata:
            continue
        mode = files[name][0]
        if mode not in {'100644', '100755'}:
            raise ValueError('non-regular export entry')
        content = contents[name]
        entries.append({'path': name, 'mode': '0755' if mode == '100755' else '0644',
                        'bytes': len(content), 'sha256': hashlib.sha256(content).hexdigest()})
    if (revision.get('schema') != 'raven-app-source/1'
            or not re.fullmatch(r'[0-9a-f]{40}', revision.get('monorepo_commit', ''))
            or revision.get('source_mode') != 'git'
            or revision.get('files') != entries
            or revision.get('tree_sha256') != hashlib.sha256(canonical(entries)).hexdigest()):
        raise ValueError('provenance does not bind this frozen export')
    return contents


def path_reason(name: str) -> str | None:
    """Frappe migrate consumes app schema/config JSON, not registries or docs."""
    path = PurePosixPath(name)
    # Tests are not production inputs.  New test fixtures of any extension are
    # harmless to an intentional historical test export; actual app fixtures
    # remain below and are still migration/configuration triggers.
    if path.parts and path.parts[0] == 'tests':
        return None
    schema_folders = {
        'doctype', 'fixtures', 'config', 'workspace', 'report', 'page',
        'print_format', 'web_form', 'notification', 'custom', 'dashboard',
        'dashboard_chart', 'number_card', 'module_def', 'translations', 'patches',
    }
    schema_json = (path.parts[0] == 'raven_chat_bridge'
                   and path.suffix.lower() == '.json'
                   and bool(set(path.parts) & schema_folders))
    if path.name == 'hooks.py' or schema_json or 'patches' in name:
        return 'Agent migration trigger (hooks.py, Frappe schema/config JSON, or patches path)'
    if name == 'MANIFEST.in':
        return 'MANIFEST.in packaging file list changed; regular deploy required'
    if (path.suffix == '.md'
            or re.fullmatch(r'[a-z][a-z_-]*\.json', name)
            or (path.parts[0] == 'contracts' and path.suffix in {'.json', '.py'})):
        return None
    if (path.parts[0] not in {'raven_chat_bridge', 'tests'}
            or path.suffix not in {'.py', '.js', '.html'}):
        return 'outside app/test Python, JavaScript, or HTML allowlist; dependency/build/config changes require regular deploy'
    if (set(path.parts) & {'doctype', 'fixtures', 'config', 'vendor', 'node_modules'}
            or path.name in {'setup.py', 'install.py', 'uninstall.py', 'migrate.py'}):
        return 'schema, configuration, dependency, or installation path'
    return None


def compatibility_section_headers_only(old: bytes, new: bytes) -> bool:
    """Allow only the Frappe 14+ (production: 16) header correction.

    Press itself still runs migrate for any changed ``patches`` path.  This
    narrow exception says the export's executable patch entries did not change;
    it is not a general exemption for patch additions, removals, or rewrites.
    """
    def entries(raw: bytes) -> dict[str, list[str]] | None:
        try:
            lines = raw.decode('utf-8').splitlines()
        except UnicodeDecodeError:
            return None
        values: dict[str, list[str]] = {}
        current = None
        for raw_line in lines:
            line = raw_line.strip()
            if not line or line.startswith('#'):
                continue
            if line.startswith('[') and line.endswith(']'):
                current = line[1:-1]
                if current not in PATCH_SECTIONS or current in values:
                    return None
                values[current] = []
                continue
            if current is None:
                return None
            values[current].append(line)
        return {section: values.get(section, []) for section in PATCH_SECTIONS} if values else None

    old_entries, new_entries = entries(old), entries(new)
    return old_entries is not None and old_entries == new_entries


def check(repo: Path, live: str, candidate: str) -> list[str]:
    reasons = []
    snapshots = []
    for label, commit in (('live', live), ('candidate', candidate)):
        if not re.fullmatch(r'[0-9a-f]{40}', commit):
            return [f'{label}: require a full app-export commit SHA']
        if git(repo, 'rev-parse', '--verify', f'{commit}^{{commit}}').decode().strip() != commit:
            return [f'{label}: not a commit']
        files = tree(repo, commit)
        if 'raven_chat_bridge/hooks.py' not in files or 'bridge/pyproject.toml' in files:
            return [f'{label}: expected an exported app repository, not the monorepo']
        try:
            contents = verify_provenance(repo, files)
        except (ValueError, KeyError, TypeError, AttributeError) as error:
            reasons.append(f'{label}: {error}')
            contents = {}
        snapshots.append((files, contents))
    (old, old_contents), (new, new_contents) = snapshots
    for name in sorted(old.keys() | new.keys()):
        if old.get(name) == new.get(name):
            continue
        if name not in new:
            reasons.append(f'{name!r}: deletion (including rename source) requires regular deploy')
            continue
        if new[name][0] != '100644' or (name in old and old[name][0] != '100644'):
            reasons.append(f'{name!r}: symlink, special file, executable or mode change')
        reason = path_reason(name)
        if (reason and name.endswith('patches.txt') and name in old
                and compatibility_section_headers_only(old_contents.get(name, b''), new_contents.get(name, b''))):
            reason = None
        if reason:
            reasons.append(f'{name!r}: {reason}')
    return reasons


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('live_app_sha')
    parser.add_argument('candidate_app_sha')
    parser.add_argument('--repo', type=Path, default=Path.cwd(), help='local exported app checkout (press-app/a0)')
    args = parser.parse_args()
    try:
        reasons = check(args.repo, args.live_app_sha, args.candidate_app_sha)
    except (OSError, subprocess.CalledProcessError, UnicodeError, ValueError):
        reasons = ['cannot read pinned app commits/provenance; check repository and fetch exact commits offline beforehand']
    if reasons:
        print('REFUSED: regular deploy required')
        for reason in reasons:
            print(f'- {reason}')
        return 1
    print('PASS: code-only file gate; content review, staging, backup and postflight still required')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
