"""Health-classified image rolls. No generation, billing or native-site mutations.

Host adapters (signed local checks, strict refusal checks, watchdog and alert)
are reviewed argv lists, never shell fragments. See production/README.md.
"""
from __future__ import annotations

import argparse
import copy
import hashlib
import json
import logging
import math
import os
import re
import stat
import subprocess
import tempfile
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from infrastructure.production import dr

ROLES = ('dispatcher', 'gateway', 'api', 'mediated-writer', 'library-worker')
SAFE_TERMINAL = {'DEPLOYED', 'REFUSED', 'ROLLED_BACK'}
ACCEPTANCE_STATE = 'x-acceptance-controller-state'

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
            try:
                body = json.loads(r.content) if len(r.content) <= 65536 else {}
            except ValueError:
                body = {}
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
    strict: float = 10

    def __post_init__(self):
        if any(not math.isfinite(v) or v <= 0 for v in (self.max_age, self.preflight, self.postroll, self.retry, self.local, self.strict)) or type(self.successes) is not int or self.successes < 1 or type(self.local) is not int:
            raise Refused('invalid_budgets')


def classify(probe, pools, generation_pool):
    """Unknown, TLS, auth, pin and retrieval failures are never upstream-only."""
    if probe.get('direct_status') in {401, 403} or probe.get('gateway_status') in {401, 403}:
        return 'auth_failure'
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


def wait_probe(backend, budgets, *, before, allow_outage=False):
    """One monotonic deadline covers subprocesses and sleeps, including retries."""
    deadline = backend.clock() + (budgets.preflight if before else budgets.postroll)
    streak = 0
    last = None
    last_kind = None
    while (remaining := deadline - backend.clock()) > 0:
        probe = backend.probe(timeout=remaining)
        if backend.clock() > deadline:
            break
        kind = classify(probe, backend.pools, backend.generation_pool)
        # A pin/identity change breaks the consecutive success streak too.
        if last is not None and probe.get('identity') != last.get('identity'):
            streak = 0
        last = probe
        if kind == 'ready' or (allow_outage and kind == 'upstream_unavailable'):
            if last_kind != kind:
                streak = 0
            streak += 1
            if streak >= budgets.successes:
                return kind, probe, backend.clock()
        else:
            streak = 0
        last_kind = kind
        if not before and kind in {'gateway_failure', 'auth_failure'}:
            return kind, probe, backend.clock()
        backend.sleep(min(budgets.retry, max(0, deadline - backend.clock())))
    kind = classify(last or {}, backend.pools, backend.generation_pool)
    # Partial success is never a successful gate.
    return kind if kind != 'ready' else 'upstream_unavailable', last or {}, None


def roll(backend, budgets=None, *, require_upstream_ready=False):
    """All preconditions precede mutation; exceptions after mutation restore."""
    budgets = budgets or Budgets()
    changed = []
    config_only = getattr(backend, 'config_only', False)
    outage_seen = False
    allow_outage = not require_upstream_ready
    baseline_kind = None
    reason = 'gateway_local_failure'
    backend.record('PREFLIGHT', changed)
    try:
        backend.preflight()
        # Both bundles must be independently startable before touching live roles.
        backend.guard_dry_runs()
        backend.local_check()
        kind, baseline, observed = wait_probe(backend, budgets, before=True, allow_outage=allow_outage)
        if observed is None or kind not in ({'ready', 'upstream_unavailable'} if allow_outage else {'ready'}):
            backend.record('REFUSED', changed, reason=kind)
            return 78
        baseline_kind = kind
        outage_seen = kind == 'upstream_unavailable'
        backend.strict_check(kind, budgets.strict)
        backend.record('CONFIG_PREFLIGHT' if config_only else 'BASELINE_CAPTURED', changed,
                       baseline_upstream_class=baseline_kind, fresh_upstream_gate=kind, upstream_identity_sha256=baseline['identity'],
                       upstream_observed_monotonic=observed)
        for role in backend.roles:
            backend.verify_bundles()
            if backend.clock() - observed >= budgets.max_age:
                kind, fresh, observed = wait_probe(backend, budgets, before=True, allow_outage=allow_outage)
                if observed is None or fresh.get('identity') != baseline.get('identity'):
                    if changed:
                        # Settle only with current, complete shared-failure evidence.
                        return settle_upstream(backend, changed, fresh, baseline, budgets)
                    backend.record('REFUSED', changed, reason='upstream_unavailable')
                    return 78
                outage_seen |= kind == 'upstream_unavailable'
                backend.strict_check(kind, budgets.strict)
                backend.verify_bundles()  # Fresh probe may outlive the run window.
            backend.record('ROLLING', [*changed, role], baseline_upstream_class=baseline_kind)
            changed.append(role)  # up can mutate before returning an error
            backend.recreate(role, budgets.local)
            backend.local_check()
            kind, post, post_observed = wait_probe(backend, budgets, before=False, allow_outage=allow_outage)
            if post.get('identity') != baseline.get('identity'):
                raise Refused('upstream_identity_changed')
            if kind == 'upstream_unavailable':
                if not allow_outage or post_observed is None:
                    return settle_upstream(backend, changed, post, baseline, budgets)
                outage_seen = True
                backend.strict_check(kind, budgets.strict)
            elif kind != 'ready':
                reason = kind
                raise Refused('gateway_local_failure')
        backend.strict_check(kind, budgets.strict)
        backend.record('DEPLOYED', changed, mode='config-only' if config_only else 'image-roll',
                       baseline_upstream_class=baseline_kind,
                       fresh_upstream_gate='upstream_unavailable' if outage_seen else 'ready',
                       local_verified=True, strict_verified=True)
        if outage_seen:
            alert_upstream(backend, changed, baseline_kind, config_only)
        return 0
    except BaseException:  # noqa: BLE001 -- restore even on operator interrupt; never log exception text
        if changed:
            backend.record('ROLLBACK_REQUIRED', changed, reason=reason, baseline_upstream_class=baseline_kind)
            try:
                backend.rollback(budgets.local)
            except BaseException:  # noqa: BLE001 -- watchdog must retain ROLLBACK_REQUIRED
                return 1
            backend.record('ROLLED_BACK', changed, reason=reason, baseline_upstream_class=baseline_kind)
        else:
            backend.record('REFUSED', changed, reason='precondition_failed')
        return 1


def alert_upstream(backend, changed, baseline_kind, config_only):
    try:
        backend.alert()
    except BaseException:  # noqa: BLE001 -- completed deployment survives alert failure/interrupt
        try:
            backend.record('DEPLOYED', changed, mode='config-only' if config_only else 'image-roll',
                           baseline_upstream_class=baseline_kind, fresh_upstream_gate='upstream_unavailable',
                           local_verified=True, strict_verified=True, alert_failed=True)
        except BaseException:  # noqa: BLE001 -- prior fsynced DEPLOYED remains authoritative
            pass


def settle_upstream(backend, changed, probe, baseline, budgets):
    if (classify(probe, backend.pools, backend.generation_pool) != 'upstream_unavailable'
            or probe.get('identity') != baseline.get('identity')):
        raise Refused('incomplete_upstream_evidence')
    backend.local_check()
    backend.strict_check('upstream_unavailable', budgets.strict)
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


def command(argv, *, timeout=180, data=None, env=None):
    try:
        result = subprocess.run(argv, input=data, text=True, capture_output=True, timeout=timeout, check=True, env=env)
    except (OSError, subprocess.SubprocessError):
        raise Refused('command_failed') from None
    return result.stdout


def acceptance_actions(config):
    """Read installed actions without modifying controller state or replay ledgers."""
    service = config['services']['gateway']
    environment = service.get('environment', {})
    if not isinstance(environment, dict):
        raise Refused('invalid_acceptance_environment')
    configuration = environment.get('ASSISTANT_GATEWAY_ACCEPTANCE_FILE')
    if not configuration:
        return []  # Unset is the gateway's documented inert mode.

    def host_path(target):
        matches = []
        for mount in service.get('volumes', []):
            root = Path(mount['target'])
            if Path(target).is_relative_to(root) and mount['type'] == 'bind' and mount.get('read_only'):
                source = Path(mount['source']) / Path(target).relative_to(root)
                if not source.is_absolute() or any(p.is_symlink() for p in (source, *source.parents)):
                    raise Refused('unsafe_acceptance_action_path')
                matches.append(source)
        if len(matches) != 1:
            raise Refused('unverified_acceptance_actions')
        return matches[0]

    try:
        settings = json.loads(host_path(configuration).read_bytes())
        directory = host_path(settings['actions_directory'])
        if not directory.is_dir():
            raise Refused('unverified_acceptance_actions')
        paths = list(directory.iterdir())
        if len(paths) > 10000:
            raise Refused('unverified_acceptance_actions')
        actions = []
        for path in paths:
            if path.is_symlink() or not path.is_file() or path.suffix != '.json' or path.stat().st_size > 16384:
                raise Refused('unverified_acceptance_actions')
            action = json.loads(path.read_bytes())['action']
            if not isinstance(action, dict) or not re.fullmatch('[0-9a-f]{32}', action.get('run_id', '')):
                raise Refused('unverified_acceptance_actions')
            actions.append(action)
        return actions
    except (OSError, ValueError, KeyError, TypeError):
        raise Refused('unverified_acceptance_actions') from None


def acceptance_state(config, *, enforce_window=True):
    """Only run-scoped local named volumes; declarations never exempt a bind."""
    declarations = config.get(ACCEPTANCE_STATE, {})
    if not isinstance(declarations, dict):
        raise Refused('invalid_acceptance_state')
    windows = set()
    actions = acceptance_actions(config) if enforce_window else []
    for kind, item in declarations.items():
        if (kind not in {'state', 'journal'} or not isinstance(item, dict)
                or set(item) != {'volume', 'owner', 'uid', 'gid', 'mode', 'run_id', 'starts_at', 'expires_at'}
                or item['owner'] != 'acceptance-controller' or item['uid'] != 10001 or item['gid'] != 10001
                or item['mode'] != '0700' or not re.fullmatch('[0-9a-f]{32}', item['run_id'])):
            raise Refused('invalid_acceptance_state')
        times = (item['starts_at'], item['expires_at'])
        if any(type(value) is not int and (not isinstance(value, str) or not re.fullmatch('[1-9][0-9]{0,11}', value)) for value in times):
            raise Refused('acceptance_window_invalid')
        start, end = map(int, times)
        if not 0 < end - start <= 14400 or (enforce_window and time.time() < start):
            raise Refused('acceptance_window_invalid')
        if enforce_window and time.time() >= end:
            if actions:
                raise Refused('acceptance_window_invalid')
            logging.getLogger(__name__).warning('acceptance_window_expired_disarmed volumes=preserved active_window=none')
        if any(action.get('run_id') != item['run_id'] for action in actions):
            raise Refused('acceptance_window_mismatch')
        windows.add((item['run_id'], start, end))
        volume = config.get('volumes', {}).get(item['volume'], {})
        if (set(volume) != {'name', 'external'} or volume.get('external') is not True
                or volume.get('name') != f"rag-acceptance-{item['run_id']}-{kind}"):
            raise Refused('invalid_acceptance_volume')
        matches = [(role, mount) for role, service in config['services'].items()
                   for mount in service.get('volumes', []) if mount.get('source') == item['volume']]
        if (not matches or any(role != 'gateway' or mount.get('type') != 'volume'
                or mount.get('target') != '/var/lib/acceptance/' + kind
                or mount.get('volume', {}).get('subpath') for role, mount in matches)):
            raise Refused('invalid_acceptance_mount')
    if actions and not windows:
        raise Refused('acceptance_window_mismatch')
    if len(windows) > 1:
        raise Refused('acceptance_window_mismatch')
    return declarations


def config_reload_only(baseline, candidate, roles):
    """Only selected roles' environment and read-only config-file sources vary."""
    before, after = copy.deepcopy(baseline), copy.deepcopy(candidate)
    for role in roles:
        left, right = before['services'][role], after['services'][role]
        left.pop('environment', None)
        right.pop('environment', None)
        if len(left.get('volumes', [])) != len(right.get('volumes', [])):
            raise Refused('config_only_bundle_change')
        for old, new in zip(left.get('volumes', []), right.get('volumes', []), strict=True):
            if old.get('source') == new.get('source'):
                continue
            for mount in (old, new):
                if mount.get('type') != 'bind' or mount.get('read_only') is not True or not Path(mount['source']).is_file():
                    raise Refused('config_reload_requires_files')
                mount['source'] = '<reviewed-config-file>'
    if before != after:
        raise Refused('config_only_bundle_change')


def fingerprint(config, *, enforce_window=True):
    declarations = acceptance_state(config, enforce_window=enforce_window)
    digest = hashlib.sha256(json.dumps(config, sort_keys=True).encode())
    for role, service in config['services'].items():
        if role not in ROLES:
            continue  # Model/data integrity belongs to the pinned local-check adapter.
        for mount in service.get('volumes', []):
            if mount['type'] == 'volume' and not mount.get('read_only'):
                volume = config.get('volumes', {}).get(mount.get('source'), {})
                acceptance = (mount.get('target', '').startswith('/var/lib/acceptance/')
                              or mount.get('source', '').startswith('acceptance-')
                              or volume.get('name', '').startswith('rag-acceptance-'))
                if acceptance and mount.get('source') not in {item['volume'] for item in declarations.values()}:
                    raise Refused('undeclared_acceptance_volume')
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
        if plan.get('mode', 'image-roll') not in {'image-roll', 'config-only'}:
            raise Refused('invalid_roll_mode')
        self.config_only = plan.get('mode') == 'config-only'
        self.recovery = recovery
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
        if self.config_only and not recovery:
            config_reload_only(self.configs['baseline'], self.configs['candidate'], self.roles)
        self.fingerprints = {name: fingerprint(config, enforce_window=not recovery) for name, config in self.configs.items()}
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
        self.check_acceptance_volumes()

    def check_acceptance_volumes(self, *, enforce_window=True, baseline_only=False):
        """Check actual Docker storage, not merely claimed Compose metadata."""
        for config in (self.configs['baseline'],) if baseline_only else self.configs.values():
            for item in acceptance_state(config, enforce_window=enforce_window and not self.recovery).values():
                name = config['volumes'][item['volume']]['name']
                volume = json.loads(command(['docker', 'volume', 'inspect', name]))[0]
                if (volume.get('Name') != name or volume.get('Driver') != 'local'
                        or volume.get('Options') or volume.get('Scope') != 'local'
                        or volume.get('Labels', {}).get('org.makka.owner') != item['owner']):
                    raise Refused('unsafe_acceptance_volume')
                source = Path(volume['Mountpoint'])
                if not source.is_absolute() or any(p.is_symlink() for p in (source, *source.parents)):
                    raise Refused('unsafe_acceptance_volume_path')
                info = source.stat()
                if not stat.S_ISDIR(info.st_mode) or (info.st_uid, info.st_gid, stat.S_IMODE(info.st_mode)) != (10001, 10001, 0o700):
                    raise Refused('unsafe_acceptance_volume_permissions')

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

    def strict_check(self, upstream_class, timeout):
        # The expired-permit adapter must exercise local refusal, never wait
        # for a GPU. Classification is context, never permission to skip proof.
        command(self.plan['strict_check'], timeout=timeout, env={
            **os.environ, 'RAG_ROLL_UPSTREAM_CLASS': upstream_class,
            'RAG_ROLL_PROBE_TIMEOUT_SECONDS': str(timeout),
        })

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
        if fingerprint(self.configs['baseline'], enforce_window=False) != self.fingerprints['baseline']:
            raise Refused('rollback_bundle_changed')
        self.check_acceptance_volumes(enforce_window=False, baseline_only=True)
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
    parser.add_argument('--require-upstream-ready', action='store_true',
                        help='require fresh ready upstream before mutation (e.g. canary enablement)')
    parser.add_argument('--strict-probe-timeout', type=float,
                        help='expired-permit/local refusal adapter deadline in seconds (default: 10)')
    args = parser.parse_args(argv)
    try:
        plan = json.loads(args.plan.read_text())
        if args.action == 'seal':
            if plan.get('mode') == 'config-only':
                config_reload_only(json.loads(Path(plan['baseline']).read_text()),
                                   json.loads(Path(plan['candidate']).read_text()), plan['roles'])
            plan['bundle_sha256'] = {name: fingerprint(json.loads(Path(plan[name]).read_text()))
                                     for name in ('baseline', 'candidate')}
            dr.atomic_json(args.plan, plan)
            return 0
        budget_values = dict(plan.get('budgets', {}))
        if args.strict_probe_timeout is not None:
            budget_values['strict'] = args.strict_probe_timeout
        budgets = Budgets(**budget_values)
        state = Path(plan['state'])
        if state.exists() and args.action == 'roll':
            raise Refused('state_exists_use_new_roll_id')
        with dr.coordination_lock(Path(plan['backup_root'])):
            if state.exists() and args.action == 'roll':
                raise Refused('state_exists_use_new_roll_id')
            # An isolated, private directory; resolved env may contain secrets.
            with tempfile.TemporaryDirectory(prefix='rag-roll-', dir=plan['scratch_root']) as temporary:
                backend = ComposeBackend(plan, state, Path(temporary), recovery=args.action == 'recover')
                result = roll(backend, budgets, require_upstream_ready=args.require_upstream_ready) if args.action == 'roll' else recover(backend, budgets)
                state_value = json.loads(state.read_text())
                report = {'status': 'BLOCKED' if result == 78 else state_value['status'],
                          'reason': state_value.get('reason'), 'mutated': state_value.get('mutated', False)}
                if 'fresh_upstream_gate' in state_value:
                    report.update(mode=state_value.get('mode', 'image-roll'),
                                  fresh_upstream_gate=state_value['fresh_upstream_gate'])
                if 'baseline_upstream_class' in state_value:
                    report['baseline_upstream_class'] = state_value['baseline_upstream_class']
                print(json.dumps(report))
                return result
    except (OSError, ValueError, KeyError, TypeError):
        print(json.dumps({'status': 'BLOCKED', 'reason': 'roll_precondition_failed'}))
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
