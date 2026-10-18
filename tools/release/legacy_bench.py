#!/usr/bin/env python3
"""Explicit, temporary root Bench discovery opt-in; never used by releases."""
from __future__ import annotations

import argparse
import os
from pathlib import Path

try:
    from .export_app_repo import ROOT, app_pyproject
except ImportError:
    from export_app_repo import ROOT, app_pyproject

MARKER = '# WP7: development tool configuration below (preserved by legacy_bench.py).'
DEV_HEADER = '''[build-system]
requires = ["setuptools>=68"]
build-backend = "setuptools.build_meta"

[project]
name = "rag-system-dev"
version = "0.0.0"
description = "Development tooling for the university assistant monorepo"
requires-python = ">=3.12"
dependencies = []

[tool.setuptools]
packages = []

'''


def configure(repo: Path, enabled: bool) -> None:
    if enabled and os.environ.get('RAVEN_BRIDGE_LEGACY_BENCH') != '1':
        raise ValueError('enable requires RAVEN_BRIDGE_LEGACY_BENCH=1')
    path = repo / 'pyproject.toml'
    _, tooling = path.read_text().split(MARKER, 1)
    header = DEV_HEADER
    if enabled:
        header = app_pyproject((repo / 'bridge/pyproject.toml').read_bytes()).decode()
        header = header.replace('[tool.setuptools]\n', '[tool.setuptools]\npackage-dir = { "" = "bridge" }\n')
        header = header.replace('where = ["."]', 'where = ["bridge"]') + '\n'
    path.write_text(header + MARKER + tooling)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    flag = parser.add_mutually_exclusive_group(required=True)
    flag.add_argument('--enable', action='store_true')
    flag.add_argument('--disable', action='store_true')
    parser.add_argument('--repo', type=Path, default=ROOT)
    args = parser.parse_args()
    try:
        configure(args.repo, args.enable)
    except ValueError as error:
        parser.exit(1, str(error) + '\n')
