"""Offline plan / explicit approved run for the independent university reranker."""
from __future__ import annotations

import argparse
import json
import subprocess
import sys
from collections.abc import Callable, Sequence

from scr.gpu_modal.retrieval_server.config import ROOT
from scr.gpu_modal.retrieval_server.config import read_manifest as load_retrieval_manifest
from scr.gpu_modal.retrieval_server.preparation import prepare

DEPLOY_COMMAND = [sys.executable, '-m', 'modal', 'deploy', '-m', 'scr.gpu_modal.retrieval_server.modal_server::app']


def run(manifest):
    import modal  # noqa: PLC0415 - run only, never imported by plan

    workspace = modal.Workspace.from_context()
    workspace.hydrate()
    if not workspace.name:
        raise ValueError('active Modal workspace unavailable')
    manifest.require_ready(workspace=workspace.name)
    prepare(manifest)
    result = subprocess.run(DEPLOY_COMMAND, cwd=ROOT, check=False, timeout=1800,
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    if result.returncode != 0:
        raise ValueError('reranker deploy failed')
    if modal.Server.from_name(manifest.app_name, manifest.server_class).get_url() != manifest.modal_url:
        raise ValueError('resolved reranker URL differs from approved origin')


def main(argv: Sequence[str] | None = None, *, execute: Callable | None = None, out=None) -> int:
    out = out or sys.stdout
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='command', required=True)
    plan = commands.add_parser('plan', help='offline; never imports Modal or allocates compute')
    plan.add_argument('--json', action='store_true')
    deploy = commands.add_parser('run', help='prepare verified weights and deploy the approved image')
    deploy.add_argument('--yes', action='store_true', help='accept warm GPU billing on the approved active workspace')
    args = parser.parse_args(argv)
    try:
        manifest = load_retrieval_manifest()
        try:
            manifest.require_ready()
            ready = True
        except ValueError:
            ready = False
        if args.command == 'plan':
            print(json.dumps({'deployment': manifest.plan(), 'readiness': 'ready' if ready else 'approval_required',
                              'command': DEPLOY_COMMAND, 'preparation': 'verified reranker safetensors only',
                              'proxy_auth': 'dedicated GATEWAY_RETRIEVAL_PROXY_TOKEN_FILE; provision separately'},
                             indent=2, sort_keys=True), file=out)
            return 0 if ready else 2
        if not ready or not args.yes:
            print('REFUSED: complete approvals and run --yes are required; nothing was contacted', file=out)
            return 2
        (execute or run)(manifest)
        print('Reranker deployed; URL matches approval. Live quality/latency/retention acceptance remains required.', file=out)
        return 0
    except Exception:  # noqa: BLE001 - deployment SDK errors may contain credentials
        print('REFUSED: reranker plan/deployment failed; verify approvals, artifacts and workspace', file=out)
        return 2


if __name__ == '__main__':
    sys.exit(main())
