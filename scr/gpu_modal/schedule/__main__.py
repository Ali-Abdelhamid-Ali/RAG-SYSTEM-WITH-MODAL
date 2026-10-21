"""Offline plan by default; --apply performs a single guarded reconciliation."""
from __future__ import annotations

import argparse
import json
from pathlib import Path

from scr.gpu_modal.manifest import load_manifest

from .contract import WakeMeasurement, load_hours
from .controller import reconcile
from .modal_capacity import ModalCapacity


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--manifest', type=Path)
    parser.add_argument('--state-file', type=Path, required=True)
    parser.add_argument('--drain-evidence', type=Path)
    parser.add_argument('--proxy-token-file', type=Path)
    parser.add_argument('--workspace', help='verified university workspace of the active deployer account')
    parser.add_argument('--environment', help='explicit approved Modal environment')
    parser.add_argument('--wake-evidence', type=Path, help='trusted lifecycle measurement JSON; never probes GPU')
    parser.add_argument('--apply', action='store_true')
    args = parser.parse_args(argv)
    try:
        manifest = load_manifest(args.manifest)
        if manifest.profile != 'production':
            raise ValueError('non-serving-test cannot control production service hours')
        if not manifest.schedule_contract_file:
            raise ValueError('set additive schedule contract file and digest in deployment manifest')
        hours = load_hours(Path(manifest.schedule_contract_file), manifest.schedule_contract_sha256)
        if hours.enabled != manifest.schedule_enabled:
            raise ValueError('schedule enabled state differs from deployment manifest')
        ModalCapacity.validate_contract(manifest, hours)
        capacity = None
        if args.apply:
            if not all((args.workspace, args.environment, args.proxy_token_file, args.drain_evidence)):
                raise ValueError('--apply requires workspace/environment/proxy-token-file/drain-evidence')
            capacity = ModalCapacity(manifest, workspace=args.workspace, environment=args.environment,
                                     proxy_token_file=args.proxy_token_file, drain_file=args.drain_evidence,
                                     drain_grace_seconds=hours.drain_grace_seconds, hours=hours)
        wake = None
        if args.wake_evidence:
            if args.wake_evidence.stat().st_size > 4096:
                raise ValueError('wake evidence size limit')
            wake = WakeMeasurement.model_validate_json(args.wake_evidence.read_bytes())
        result = reconcile(hours, manifest.schedule_contract_sha256, args.state_file, capacity, dry_run=not args.apply, wake=wake)
    except Exception:  # noqa: BLE001 -- control-plane SDK errors must never print credentials/response bodies
        # Never print config input, paths, SDK exception bodies or credentials.
        print(json.dumps({'error': 'schedule_configuration_refused'}))
        return 2
    print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
