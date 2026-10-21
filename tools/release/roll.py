"""Health-classified image rolls. No generation, billing or native-site mutations.

Host adapters (signed local checks, strict refusal checks, watchdog and alert)
are reviewed argv lists, never shell fragments. See production/README.md.
"""
from __future__ import annotations

import argparse
import copy
import hashlib
import json
import math
import re
import subprocess
import tempfile
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from infrastructure.production import dr

ROLES = ('dispatcher', 'gateway', 'api', 'mediated-writer', 'library-worker')
SAFE_TERMINAL = {'DEPLOYED', 'REFUSED', 'ROLLED_BACK'}

# Runs inside the existing gateway: credentials never leave its runtime. Only
# bounded, selected metadata is emitted; HTTP exceptions/bodies are not logged.
PROBE = r'''
import hashlib, json, os, ssl
from pathlib import Path
import httpx
from scr.gpu_modal.gateway.config import GatewaySettings
from scr.gpu_modal.gateway.app import _deployment_evidence
from scr.gpu_modal.manifest import load_manifest
s = GatewaySettings.from_env()
s.validate_egress()
m = load_manifest()
m.require_ready()
if s.generation_mode != 'strict' or s.medmo_url != m.modal_url:
    raise ValueError('strict_runtime_required')
ca = Path(os.environ['SSL_CERT_FILE'])
context = ssl.create_default_context(cafile=str(ca))
result = {'identity': hashlib.sha256(json.dumps({
    'deployment': _deployment_evidence()['deployment'],
    'origin_sha256': hashlib.sha256(m.modal_url.encode()).hexdigest(),
    'ca_sha256': hashlib.sha256(ca.read_bytes()).hexdigest(),
}, sort_keys=True).encode()).hexdigest()}
with httpx.Client(verify=context, trust_env=False, follow_redirects=False,
                  timeout=httpx.Timeout(10, connect=3)) as c:
    for name, url, headers in (
        ('direct', m.modal_url + '/readyz', {'Authorization': 'Bearer ' + s.modal_proxy_token}),
        ('gateway', 'https://gateway:8443/readyz?probe=upstream', {}),
    ):
        try:
            r = c.get(url, headers=headers)
            result[name + '_status'] = r.status_code
            body = json.loads(r.content) if len(r.content) <= 65536 else {}
            if name == 'direct':
                result['direct_ready'] = body == {'status': 'ready'}
            else:
                result['verified'] = body.get('verified') is True
                result['generation'] = body.get('generation')
                result['pins_match'] = body.get('deployment') == _deployment_evidence()['deployment']
                result['pools'] = {k: v.get('upstream') for k,v in body.get('pools', {}).items()}
        except (httpx.HTTPError, ValueError, TypeError, AttributeError):
            result[name + '_status'] = 0
print(json.dumps(result))
'''


class Refused(ValueError):
    """Only literal, metadata-only reason codes belong in this exception."""


@dataclass(frozen=True)
class Budgets:
    max_age: float = 120
    preflight: float = 120
    postroll: float = 120
    retry: float = 10
    successes: int = 3
    local: int = 180

    def __post_init__(self):
        if any(not math.isfinite(v) or v <= 0 for v in (self.max_age, self.preflight, self.postroll, self.retry, self.local)) or type(self.successes) is not int or self.successes < 1 or type(self.local) is not int:
            raise Refused('invalid_budgets')


def classify(probe, pools, generation_pool):
    """Unknown, TLS, auth, pin and retrieval failures are never upstream-only."""
    states = probe.get('pools', {})
    if (probe.get('verified') is not True or probe.get('pins_match') is not True
            or probe.get('generation') != 'enabled' or set(states) != set(pools)
            or not re.fullmatch('[0-9a-f]{64}', probe.get('identity', ''))):
        return 'gateway_failure'
    if (probe.get('direct_status') == 200 and probe.get('direct_ready') is True
            and probe.get('gateway_status') == 200 and all(v == 'ready' for v in states.values())):
        return 'ready'
    if (probe.get('direct_status') == probe.get('gateway_status') == 503
            and states.get(generation_pool) in {'not_ready', 'circuit_open'}
            and all(v == 'ready' for k, v in states.items() if k != generation_pool)):
        return 'upstream_unavailable'
    return 'gateway_failure'


def wait_probe(backend, budgets, *, before):
    """One monotonic deadline covers subprocesses and sleeps, including retries."""
    deadline = backend.clock() + (budgets.preflight if before else budgets.postroll)
    streak = 0
    last = None
    while (remaining := deadline - backend.clock()) > 0:
        probe = backend.probe(timeout=remaining)
        if backend.clock() > deadline:
            break
        kind = classify(probe, backend.pools, backend.generation_pool)
        # A pin/identity change breaks the consecutive success streak too.
        if last is not None and probe.get('identity') != last.get('identity'):
            streak = 0
        last = probe
        if kind == 'ready':
            streak += 1
            if streak >= budgets.successes:
                return kind, probe, backend.clock()
        else:
            streak = 0
        if not before and kind == 'gateway_failure':
            return kind, probe, backend.clock()
        backend.sleep(min(budgets.retry, max(0, deadline - backend.clock())))
    kind = classify(last or {}, backend.pools, backend.generation_pool)
    # Partial success is never a successful gate.
    return kind if kind != 'ready' else 'upstream_unavailable', last or {}, None


def roll(backend, budgets=None):
    """All preconditions precede mutation; exceptions after mutation restore."""
    budgets = budgets or Budgets()
    changed = []
    backend.record('PREFLIGHT', changed)
    try:
        backend.preflight()
        # Both bundles must be independently startable before touching live roles.
        backend.guard_dry_runs()
        backend.local_check()
        kind, baseline, observed = wait_probe(backend, budgets, before=True)
        if kind != 'ready' or observed is None:
            backend.record('REFUSED', changed, reason='upstream_unavailable')
            return 78
        backend.record('UPSTREAM_READY', changed, upstream_identity_sha256=baseline['identity'],
                       upstream_observed_monotonic=observed)
        for role in backend.roles:
            backend.verify_bundles()
            if backend.clock() - observed >= budgets.max_age:
                kind, fresh, observed = wait_probe(backend, budgets, before=True)
                if kind != 'ready' or observed is None or fresh.get('identity') != baseline.get('identity'):
                    if changed:
                        # Settle only with current, complete shared-failure evidence.
                        return settle_upstream(backend, changed, fresh, baseline)
                    backend.record('REFUSED', changed, reason='upstream_unavailable')
                    return 78
            backend.record('ROLLING', [*changed, role])
            changed.append(role)  # up can mutate before returning an error
            backend.recreate(role, budgets.local)
            backend.local_check()
            kind, post, _ = wait_probe(backend, budgets, before=False)
            if post.get('identity') != baseline.get('identity'):
                raise Refused('upstream_identity_changed')
            if kind == 'upstream_unavailable':
                return settle_upstream(backend, changed, post, baseline)
            if kind != 'ready':
                raise Refused('gateway_local_failure')
        backend.record('DEPLOYED', changed)
        return 0
    except BaseException:  # noqa: BLE001 -- restore even on operator interrupt; never log exception text
        if changed:
            backend.record('ROLLBACK_REQUIRED', changed, reason='gateway_local_failure')
            try:
                backend.rollback(budgets.local)
            except BaseException:  # noqa: BLE001 -- watchdog must retain ROLLBACK_REQUIRED
                return 1
            backend.record('ROLLED_BACK', changed, reason='gateway_local_failure')
        else:
            backend.record('REFUSED', changed, reason='precondition_failed')
        return 1


def settle_upstream(backend, changed, probe, baseline):
    if (classify(probe, backend.pools, backend.generation_pool) != 'upstream_unavailable'
            or probe.get('identity') != baseline.get('identity')):
        raise Refused('incomplete_upstream_evidence')
    backend.local_check()
    backend.strict_check()
    backend.record('BLOCKED_UPSTREAM_UNAVAILABLE', changed, reason='upstream_unavailable',
                   local_verified=True, shared_failure_confirmed=True, strict_verified=True)
    # Alert failure must not convert a durably settled upstream outage to rollback.
    try:
        backend.alert()
    except BaseException:  # noqa: BLE001 -- durable upstream settlement survives alert failure/interrupt
        try:
            backend.record('BLOCKED_UPSTREAM_UNAVAILABLE', changed, reason='upstream_unavailable',
                           local_verified=True, shared_failure_confirmed=True, strict_verified=True, alert_failed=True)
        except BaseException:  # noqa: BLE001 -- prior fsynced settlement remains authoritative
            pass
    return 78


def command(argv, *, timeout=180, data=None):
    try:
        result = subprocess.run(argv, input=data, text=True, capture_output=True, timeout=timeout, check=True)
    except (OSError, subprocess.SubprocessError):
        raise Refused('command_failed') from None
    return result.stdout


def fingerprint(config):
    digest = hashlib.sha256(json.dumps(config, sort_keys=True).encode())
    for role, service in config['services'].items():
        if role not in ROLES:
            continue  # Model/data integrity belongs to the pinned local-check adapter.
        for mount in service.get('volumes', []):
            if mount['type'] != 'bind':
                continue
            source = Path(mount['source'])
            if not mount.get('read_only'):
                raise Refused('writable_runtime_bind')
            if any(p.is_symlink() for p in (source, *source.parents)):
                raise Refused('mutable_runtime_symlink')
            if mount['target'].startswith(('/app', '/opt/rag')) or source.suffix in {'.py', '.sh'}:
                raise Refused('host_executable_mount')
            files = sorted(source.rglob('*')) if source.is_dir() else [source]
            if not source.exists():
                raise Refused('missing_runtime_bind')
            for file in files:
                if file.is_symlink():
                    raise Refused('mutable_runtime_symlink')
                if file.is_file():
                    digest.update(str(file).encode())
                    digest.update(hashlib.sha256(file.read_bytes()).digest())
    return digest.hexdigest()


class ComposeBackend:
    clock = staticmethod(time.monotonic)
    sleep = staticmethod(time.sleep)

    def __init__(self, plan, state, scratch, *, recovery=False):
        self.plan, self.state, self.scratch = plan, state, scratch
        self.roles = plan['roles']
        self.pools, self.generation_pool = plan['pools'], plan['generation_pool']
        if (not self.roles or len(set(self.roles)) != len(self.roles) or set(self.roles) - set(ROLES)
                or self.generation_pool not in self.pools or not self.pools
                or self.roles != sorted(self.roles, key=ROLES.index)):
            raise Refused('invalid_roles_or_pools')
        for hook in ('local_check', 'strict_check', 'watchdog_check', 'alert'):
            argv = plan[hook]
            if not isinstance(argv, list) or not argv or not all(isinstance(v, str) for v in argv) or not Path(argv[0]).is_absolute():
                raise Refused('invalid_adapter_command')
        self.configs = {}
        for name in ('baseline',) if recovery else ('baseline', 'candidate'):
            path = Path(plan[name])
            config = json.loads(path.read_text())
            if (not config.get('name') or not set(self.roles) <= set(config['services'])
                    or 'gateway' not in config['services']):
                raise Refused('invalid_compose_bundle')
            for service in config['services'].values():
                image = service.get('image', '')
                if not re.fullmatch(r'(?:sha256:[0-9a-f]{64}|[^\s]+@sha256:[0-9a-f]{64})', image) or 'build' in service:
                    raise Refused('immutable_images_required')
            self.configs[name] = config
        if not recovery and self.configs['baseline']['name'] != self.configs['candidate']['name']:
            raise Refused('compose_project_changed')
        self.fingerprints = {name: fingerprint(config) for name, config in self.configs.items()}
        if any(plan['bundle_sha256'].get(name) != value for name, value in self.fingerprints.items()):
            raise Refused('unsealed_or_changed_bundle')
        self.paths = {}
        for name, config in self.configs.items():
            path = scratch / (name + '.json')
            path.write_text(json.dumps(config).replace('$', '$$'))
            path.chmod(0o600)
            self.paths[name] = path

    def dc(self, bundle, *args, timeout=180, data=None):
        return command(['docker', 'compose', '-f', str(self.paths[bundle]), *args], timeout=timeout, data=data)

    def record(self, status, changed, **metadata):
        dr.atomic_json(self.state, {'status': status, 'changed_roles': changed, 'mutated': bool(changed),
                                  'observed_at_utc': datetime.now(UTC).isoformat(),
                                  'bundle_sha256': self.fingerprints, **metadata})

    def verify_bundles(self):
        for name, config in self.configs.items():
            if fingerprint(config) != self.fingerprints[name]:
                raise Refused('runtime_bundle_changed')

    def preflight(self):
        command(self.plan['watchdog_check'])
        self.verify_bundles()
        for bundle in self.configs:
            self.dc(bundle, 'config', '--quiet')
            for role, service in self.configs[bundle]['services'].items():
                image = json.loads(command(['docker', 'image', 'inspect', service['image']]))[0]
                if role in self.roles and not service.get('user') and image['Config'].get('User') not in {'10001', '10001:10001'}:
                    raise Refused('unexpected_runtime_uid')

    def guard_dry_runs(self):
        for bundle, config in self.configs.items():
            isolated = copy.deepcopy(config)
            for role in self.roles:
                service = isolated['services'][role]
                service.pop('networks', None)
                service.pop('ports', None)
                service.pop('depends_on', None)
                service['network_mode'] = 'none'
                service['read_only'] = True
                service['restart'] = 'no'
                if str(service.get('user', '10001')) not in {'10001', '10001:10001'}:
                    raise Refused('unexpected_runtime_uid')
                service['user'] = '10001:10001'
                for mount in service.get('volumes', []):
                    mount['read_only'] = True
            path = self.scratch / (bundle + '-guard.json')
            path.write_text(json.dumps(isolated).replace('$', '$$'))
            path.chmod(0o600)
            for role in self.roles:
                command(['docker', 'compose', '-f', str(path), 'run', '--rm', '--no-deps', '-T', '--pull', 'never',
                         '--entrypoint', 'python', role, '/opt/rag/runtime_guard.py', 'python', '-c', 'pass'])
        self.verify_bundles()

    def local_check(self):
        command(self.plan['local_check'])

    def strict_check(self):
        command(self.plan['strict_check'])

    def alert(self):
        command(self.plan['alert'])

    def probe(self, timeout):
        try:
            raw = self.dc('baseline', 'exec', '-T', 'gateway', 'python', '-', timeout=timeout, data=PROBE)
            value = json.loads(raw)
            return value if isinstance(value, dict) else {}
        except (Refused, ValueError):
            return {}

    def recreate(self, role, timeout):
        self.dc('candidate', 'up', '-d', '--no-deps', '--pull', 'never', '--wait', '--wait-timeout', str(timeout), role, timeout=timeout + 10)

    def rollback(self, timeout):
        # Rollback must remain possible if candidate files changed. Validate the
        # independent baseline, never require candidate files in this path.
        if fingerprint(self.configs['baseline']) != self.fingerprints['baseline']:
            raise Refused('rollback_bundle_changed')
        for role in self.roles:
            self.dc('baseline', 'up', '-d', '--no-deps', '--pull', 'never', '--wait', '--wait-timeout', str(timeout), role, timeout=timeout + 10)
        self.local_check()


def recover(backend, budgets):
    """Independent watchdog entry: acquire shared lock before inspecting state."""
    try:
        state = json.loads(backend.state.read_text())
    except (OSError, ValueError):
        state = {}
    if state.get('status') in SAFE_TERMINAL:
        return 0
    if (state.get('status') == 'BLOCKED_UPSTREAM_UNAVAILABLE'
            and all(state.get(k) is True for k in ('local_verified', 'shared_failure_confirmed', 'strict_verified'))):
        return 78
    backend.rollback(budgets.local)
    backend.record('ROLLED_BACK', state.get('changed_roles', []), reason='controller_state_lost')
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=('seal', 'roll', 'recover'))
    parser.add_argument('--plan', type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        plan = json.loads(args.plan.read_text())
        if args.action == 'seal':
            plan['bundle_sha256'] = {name: fingerprint(json.loads(Path(plan[name]).read_text()))
                                     for name in ('baseline', 'candidate')}
            dr.atomic_json(args.plan, plan)
            return 0
        budgets = Budgets(**plan.get('budgets', {}))
        state = Path(plan['state'])
        if state.exists() and args.action == 'roll':
            raise Refused('state_exists_use_new_roll_id')
        with dr.coordination_lock(Path(plan['backup_root'])):
            if state.exists() and args.action == 'roll':
                raise Refused('state_exists_use_new_roll_id')
            # An isolated, private directory; resolved env may contain secrets.
            with tempfile.TemporaryDirectory(prefix='rag-roll-', dir=plan['scratch_root']) as temporary:
                backend = ComposeBackend(plan, state, Path(temporary), recovery=args.action == 'recover')
                result = roll(backend, budgets) if args.action == 'roll' else recover(backend, budgets)
                state_value = json.loads(state.read_text())
                print(json.dumps({'status': 'BLOCKED' if result == 78 else state_value['status'],
                                  'reason': state_value.get('reason'), 'mutated': state_value.get('mutated', False)}))
                return result
    except (OSError, ValueError, KeyError, TypeError):
        print(json.dumps({'status': 'BLOCKED', 'reason': 'roll_precondition_failed'}))
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
