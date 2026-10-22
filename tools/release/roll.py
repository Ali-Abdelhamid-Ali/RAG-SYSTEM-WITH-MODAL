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


# Use the identical identity algorithm as the live probe, without any HTTP.
PIN_EVIDENCE = PROBE.split('with httpx.Client', 1)[0] + r'''
result.update(deployment=_deployment_evidence()['deployment'])
print(json.dumps(result))
'''
WORKER_PINS = r'''
import hashlib, json, os
from pathlib import Path
from contracts.assistant_v2.models import VersionPins, Deployment
p = Path(os.environ['ASSISTANT_PIN_MANIFEST_FILE'])
v = json.loads(p.read_bytes())
pins = VersionPins.model_validate(v['pins'])
d = Deployment.model_validate(v['deployment'])
print(json.dumps({'image_digest': pins.image_digest,
                  'approval_version': d.approval_version, 'sha256': hashlib.sha256(p.read_bytes()).hexdigest()}))
'''
MARKER_TARGET = '/run/rag-dr/readers-ready.json'
PIN_NAMES = ('ASSISTANT_PIN_MANIFEST_FILE', 'ASSISTANT_RETRIEVAL_MANIFEST_FILE')


def host_file(service, target):
    """Resolve only reviewed read-only binds, including a marker file overlay."""
    matches = []
    for mount in service.get('volumes', []):
        root = Path(mount['target'])
        if Path(target).is_relative_to(root):
            if mount['type'] != 'bind' or mount.get('read_only') is not True:
                raise Refused('pin_transition_requires_readonly_binds')
            matches.append((len(root.parts), Path(mount['source']) / Path(target).relative_to(root)))
    if not matches:
        raise Refused('pin_transition_mount_missing')
    matches.sort(reverse=True)
    if len(matches) > 1 and matches[0][0] == matches[1][0]:
        raise Refused('pin_transition_mount_ambiguous')
    source = matches[0][1]
    if not source.is_absolute() or any(p.is_symlink() for p in (source, *source.parents)):
        raise Refused('pin_transition_mount_unsafe')
    return source


def transition_shape(baseline, candidate, roles, marker):
    """Pin transition changes only manifest sources and the attested marker."""
    before, after = copy.deepcopy(baseline), copy.deepcopy(candidate)
    for role in roles:
        left, right = before['services'][role], after['services'][role]
        environment = left.get('environment', {})
        allowed = {environment[name] for name in (*PIN_NAMES, 'ASSISTANT_MODAL_MANIFEST') if name in environment}
        # A single overlay is the sole exception to config-only's mount shape.
        for service in (left, right):
            overlays = [m for m in service.get('volumes', []) if m['target'] == MARKER_TARGET]
            if len(overlays) > 1:
                raise Refused('pin_transition_marker_ambiguous')
            for mount in overlays:
                if mount['type'] != 'bind' or mount.get('read_only') is not True:
                    raise Refused('pin_transition_marker_unsafe')
                if service is right and Path(mount['source']) != marker:
                    raise Refused('pin_transition_marker_mismatch')
                service['volumes'].remove(mount)
        if len(left.get('volumes', [])) != len(right.get('volumes', [])):
            raise Refused('pin_transition_bundle_change')
        for old, new in zip(left.get('volumes', []), right.get('volumes', []), strict=True):
            if old.get('source') != new.get('source'):
                if old['target'] not in allowed or old['target'] == environment.get('ASSISTANT_RETRIEVAL_MANIFEST_FILE'):
                    raise Refused('pin_transition_unrelated_config_change')
                for mount in (old, new):
                    if mount['type'] != 'bind' or mount.get('read_only') is not True or not Path(mount['source']).is_file():
                        raise Refused('pin_transition_requires_files')
                    mount['source'] = '<approved-pin-file>'
    if before != after:
        raise Refused('pin_transition_bundle_change')


def declared_transition(plan, configs):
    settings = plan['pin_transition']
    key = dr.transition_key(Path(settings['signing_key']))
    records = dr.transition_journal(Path(settings['journal_directory']), key)
    matches = [r for r in records if r['signature'] == settings.get('signature')]
    if len(matches) != 1:
        raise Refused('pin_transition_not_declared')
    declaration = matches[0]['declaration']
    requests = [r for r in records if r['signature'] == declaration.get('request_signature')]
    if (declaration.get('phase') != 'attested' or len(requests) != 1
            or requests[0]['declaration'].get('phase') != 'requested'
            or any(requests[0]['declaration'].get(k) != declaration.get(k) for k in
                   ('roll_id', 'state', 'from_identity', 'to_identity', 'from_probe_identity', 'to_probe_identity',
                    'approval', 'operator', 'from_pin_hashes', 'to_pin_hashes'))):
        raise Refused('pin_transition_request_mismatch')
    if (declaration['roll_id'] != settings['roll_id'] or declaration['state'] != plan['state']
            or declaration['bundle_sha256'] != plan['bundle_sha256']
            or declaration['approval'] != settings['approval'] or declaration['operator'] != settings['operator']
            or declaration['from_identity'] != settings['from_identity'] or declaration['to_identity'] != settings['to_identity']):
        raise Refused('pin_transition_declaration_mismatch')
    marker = Path(settings['marker'])
    transition_shape(configs['baseline'], configs['candidate'], plan['roles'], marker)
    if dr.digest_file(marker) != declaration['marker_sha256']:
        raise Refused('pin_transition_marker_changed')
    proof = json.loads(marker.read_bytes())
    if (proof != declaration['attestation'] or proof['pins'] != declaration['to_pin_hashes']
            or dr.journal_state(Path(settings['dr_directory'])) != {k: proof[k] for k in ('journal_sha256', 'sequence')}):
        raise Refused('pin_transition_journal_changed')
    return declaration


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
    transition = getattr(backend, 'transition', None)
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
        if transition and baseline.get('identity') != transition['from_probe_identity']:
            raise Refused('pin_transition_baseline_mismatch')
        expected_identity = baseline['identity']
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
                if observed is None or fresh.get('identity') != expected_identity:
                    if changed:
                        # Settle only with current, complete shared-failure evidence.
                        return settle_upstream(backend, changed, fresh, {**baseline, 'identity': expected_identity}, budgets)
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
            if transition and role == 'gateway':
                expected_identity = transition['to_probe_identity']
            if post.get('identity') != expected_identity:
                reason = 'upstream_identity_changed'
                raise Refused('upstream_identity_changed')
            if kind == 'upstream_unavailable':
                if not allow_outage or post_observed is None:
                    return settle_upstream(backend, changed, post, {**baseline, 'identity': expected_identity}, budgets)
                outage_seen = True
                backend.strict_check(kind, budgets.strict)
            elif kind != 'ready':
                reason = kind
                raise Refused('gateway_local_failure')
        if transition:
            backend.verify_pin_consumers()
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
        self.transition = None
        if plan.get('pin_transition') and not recovery:
            if not self.config_only or not {'dispatcher', 'gateway', 'mediated-writer'} <= set(self.roles):
                raise Refused('pin_transition_roles_required')
            self.transition = declared_transition(plan, self.configs)
        if self.config_only and not recovery and not self.transition:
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
        if self.transition:
            metadata['pin_transition_signature'] = self.plan['pin_transition']['signature']
        if self.plan.get('attestation_running_roles'):
            metadata['attestation_restarted_roles'] = self.plan['attestation_running_roles']
        dr.atomic_json(self.state, {'status': status, 'changed_roles': changed,
                                  'mutated': bool(changed) or bool(self.plan.get('attestation_running_roles')),
                                  'observed_at_utc': datetime.now(UTC).isoformat(),
                                  'bundle_sha256': self.fingerprints, **metadata})

    def verify_bundles(self):
        for name, config in self.configs.items():
            if fingerprint(config) != self.fingerprints[name]:
                raise Refused('runtime_bundle_changed')
        self.check_acceptance_volumes()
        if self.transition:
            declared_transition(self.plan, self.configs)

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

    def cpu_evidence(self, bundle, role, script):
        isolated = copy.deepcopy(self.configs[bundle])
        service = isolated['services'][role]
        for field in ('networks', 'ports', 'depends_on'):
            service.pop(field, None)
        service.update(network_mode='none', read_only=True, restart='no', user='10001:10001')
        for mount in service.get('volumes', []):
            mount['read_only'] = True
        path = self.scratch / (bundle + '-' + role + '-evidence.json')
        path.write_text(json.dumps(isolated).replace('$', '$$'))
        path.chmod(0o600)
        return json.loads(command(['docker', 'compose', '-f', str(path), 'run', '--rm', '--no-deps', '-T',
                                   '--pull', 'never', '--entrypoint', 'python', role, '-c', script]))

    def verify_pin_consumers(self):
        """Read the actual recreated containers, using their production loaders."""
        declaration = self.transition
        live = json.loads(self.dc('candidate', 'exec', '-T', 'gateway', 'python', '-c', PIN_EVIDENCE))
        if (live['identity'] != declaration['to_probe_identity']
                or live['deployment']['image_digest'] != declaration['to_identity']
                or live['deployment']['approval_version'] != declaration['approval']):
            raise Refused('pin_transition_gateway_not_loaded')
        for role in ('dispatcher', 'mediated-writer'):
            value = json.loads(self.dc('candidate', 'exec', '-T', role, 'python', '-c', WORKER_PINS))
            if (value['image_digest'] != declaration['to_identity']
                    or value['approval_version'] != declaration['approval']
                    or value['sha256'] != declaration['to_pin_hashes']['ASSISTANT_PIN_MANIFEST_FILE']):
                raise Refused('pin_transition_worker_not_loaded')
        self.verify_bundles()

    def recreate(self, role, timeout):
        self.dc('candidate', 'up', '-d', '--no-deps', '--pull', 'never', '--wait', '--wait-timeout', str(timeout), role, timeout=timeout + 10)

    def rollback(self, timeout):
        # Rollback must remain possible if candidate files changed. Validate the
        # independent baseline, never require candidate files in this path.
        if fingerprint(self.configs['baseline'], enforce_window=False) != self.fingerprints['baseline']:
            raise Refused('rollback_bundle_changed')
        self.check_acceptance_volumes(enforce_window=False, baseline_only=True)
        restore_roles = self.plan.get('attestation_running_roles', self.roles)
        if not set(restore_roles) <= set(ROLES) & set(self.configs['baseline']['services']):
            raise Refused('invalid_attestation_restore_roles')
        for role in sorted(set(self.roles) | set(restore_roles), key=ROLES.index):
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


def prepare_pin_transition(plan, plan_path, args, scratch):
    """Under the backup lock, make a recoverable stopped-target declaration.

    Publish baseline recovery information BEFORE stopping anything. Candidate
    marker creation never edits the old marker or copies the tombstone ledger.
    """
    settings = plan['pin_transition']
    if plan.get('mode') != 'config-only' or not {'dispatcher', 'gateway', 'mediated-writer'} <= set(plan['roles']):
        raise Refused('pin_transition_requires_config_only_roles')
    for value in (args.from_identity, args.to_identity):
        if not isinstance(value, str) or not re.fullmatch('[0-9a-f]{64}', value):
            raise Refused('pin_transition_identity_required')
    for value in (args.approval, args.operator, settings['roll_id']):
        if not isinstance(value, str) or not re.fullmatch('[A-Za-z0-9_.@-]{1,128}', value):
            raise Refused('pin_transition_operator_approval_required')
    if args.from_identity == args.to_identity or settings.get('signature'):
        raise Refused('pin_transition_requires_new_declaration')
    key = dr.transition_key(Path(settings['signing_key']))
    records = dr.transition_journal(Path(settings['journal_directory']), key)
    if any(r['declaration']['roll_id'] == settings['roll_id'] for r in records):
        raise Refused('transition_already_declared')
    configs = {name: json.loads(Path(plan[name]).read_bytes()) for name in ('baseline', 'candidate')}
    # Before attestation the ordinary config-only shape must already pass.
    config_reload_only(configs['baseline'], configs['candidate'], plan['roles'])
    marker = Path(settings['marker'])
    if (not marker.is_absolute() or marker.exists() or any(p.is_symlink() for p in (marker, *marker.parents))
            or not marker.parent.is_dir() or marker.parent == Path(settings['dr_directory'])
            or marker.is_relative_to(Path(settings['dr_directory']))
            or Path(settings['journal_directory']).is_relative_to(Path(settings['dr_directory']))
            or marker.parent == Path(settings['journal_directory'])):
        raise Refused('pin_transition_requires_new_isolated_marker')
    baseline_marker = host_file(configs['baseline']['services']['mediated-writer'], MARKER_TARGET)
    old_marker = json.loads(dr.private_file(baseline_marker))
    expected = {}
    for name, config in configs.items():
        for role in plan['roles']:
            service = config['services'][role]
            if host_file(service, MARKER_TARGET) != baseline_marker:
                raise Refused('pin_transition_shared_journal_required')
            if host_file(service, '/run/rag-dr/tombstones.jsonl') != Path(settings['dr_directory']) / 'tombstones.jsonl':
                raise Refused('pin_transition_shared_journal_required')
        worker = config['services']['mediated-writer']
        expected[name] = {key: dr.digest_file(host_file(worker, worker['environment'][key])) for key in PIN_NAMES}
        for role in ('dispatcher', 'mediated-writer'):
            worker = config['services'][role]
            if {key: dr.digest_file(host_file(worker, worker['environment'][key])) for key in PIN_NAMES} != expected[name]:
                raise Refused('pin_transition_worker_pins_disagree')
            value = json.loads(host_file(worker, worker['environment'][PIN_NAMES[0]]).read_bytes())
            identity = args.from_identity if name == 'baseline' else args.to_identity
            if (value['pins']['image_digest'] != identity
                    or (name == 'candidate' and value['deployment']['approval_version'] != args.approval)):
                raise Refused('pin_transition_approval_or_identity_mismatch')
    if old_marker.get('pins') != expected['baseline']:
        raise Refused('pin_transition_baseline_marker_mismatch')
    # No unrelated runtime config, endpoint, token, image, or retrieval change.
    transition_shape(configs['baseline'], configs['candidate'], plan['roles'], baseline_marker)
    if expected['baseline'][PIN_NAMES[1]] != expected['candidate'][PIN_NAMES[1]]:
        raise Refused('pin_transition_retrieval_changed')
    settings.update(from_identity=args.from_identity, to_identity=args.to_identity,
                    approval=args.approval, operator=args.operator)
    plan['bundle_sha256'] = {'baseline': fingerprint(configs['baseline'])}
    dr.atomic_json(plan_path, plan)
    state = Path(plan['state'])
    baseline = ComposeBackend(plan, state, scratch, recovery=True)
    baseline.preflight()
    baseline.guard_dry_runs()
    baseline.local_check()
    # Offline metadata uses the exact live probe identity algorithm.
    baseline.configs['candidate'] = configs['candidate']
    candidate_path = scratch / 'candidate-before-attestation.json'
    candidate_path.write_text(json.dumps(configs['candidate']).replace('$', '$$'))
    candidate_path.chmod(0o600)
    baseline.paths['candidate'] = candidate_path
    evidence = {name: baseline.cpu_evidence(name, 'gateway', PIN_EVIDENCE) for name in configs}
    for name, identity in (('baseline', args.from_identity), ('candidate', args.to_identity)):
        value = evidence[name]
        if (not re.fullmatch('[0-9a-f]{64}', value['identity']) or value['deployment']['image_digest'] != identity
                or (name == 'candidate' and value['deployment']['approval_version'] != args.approval)):
            raise Refused('pin_transition_gateway_approval_mismatch')
    for config in configs.values():
        fingerprint(config)  # Validate candidate binds/images before stopping readers.
    running = baseline.dc('baseline', 'ps', '--status', 'running', '--services').splitlines()
    if not set(plan['roles']) <= set(running):
        raise Refused('pin_transition_baseline_not_running')
    plan['attestation_running_roles'] = sorted(set(running) & set(ROLES), key=ROLES.index)
    dr.atomic_json(plan_path, plan)
    request = {
        'phase': 'requested', 'roll_id': settings['roll_id'], 'state': plan['state'],
        'from_identity': args.from_identity, 'to_identity': args.to_identity,
        'from_probe_identity': evidence['baseline']['identity'], 'to_probe_identity': evidence['candidate']['identity'],
        'approval': args.approval, 'operator': args.operator, 'observed_at_utc': datetime.now(UTC).isoformat(),
        'from_pin_hashes': expected['baseline'], 'to_pin_hashes': expected['candidate'],
        'baseline_sha256': plan['bundle_sha256']['baseline'], 'initial_candidate_sha256': fingerprint(configs['candidate']),
    }
    requested = dr.declare_pin_transition(Path(settings['journal_directory']), key, request)
    # Recovery validates only baseline; candidate is not yet approved/sealed.
    baseline.configs.pop('candidate')
    baseline.record('ROLLBACK_REQUIRED', plan['attestation_running_roles'], reason='pin_transition_attestation')
    try:
        targets = [role for role in ROLES if role in configs['baseline']['services']]
        baseline.dc('baseline', 'stop', *targets)
        if set(baseline.dc('baseline', 'ps', '--status', 'running', '--services').splitlines()) & set(ROLES):
            raise Refused('pin_transition_readers_running')
        proof = json.loads(baseline.dc('candidate', 'run', '--rm', '--no-deps', '-T', '--pull', 'never',
                                      '--entrypoint', 'python', 'mediated-writer',
                                      '-m', 'infrastructure.production.dr', 'attest', '/run/rag-dr'))
        dr.approve_pin_transition(Path(settings['dr_directory']), marker, expected['candidate'], proof, baseline_marker=baseline_marker)
        info = baseline_marker.stat()
        os.chown(marker, info.st_uid, info.st_gid)
        marker.chmod(stat.S_IMODE(info.st_mode))
        if (fingerprint(configs['baseline']) != plan['bundle_sha256']['baseline']
                or fingerprint(configs['candidate']) != request['initial_candidate_sha256']):
            raise Refused('pin_transition_bundle_changed_during_attestation')
        attested = copy.deepcopy(configs['candidate'])
        for role in plan['roles']:
            mounts = attested['services'][role].setdefault('volumes', [])
            mounts[:] = [m for m in mounts if m['target'] != MARKER_TARGET]
            mounts.append({'type': 'bind', 'source': str(marker), 'target': MARKER_TARGET, 'read_only': True,
                           'bind': {'create_host_path': False}})
        transition_shape(configs['baseline'], attested, plan['roles'], marker)
        candidate = marker.parent / 'candidate-attested.json'
        if candidate.exists():
            raise Refused('pin_transition_candidate_exists')
        dr.atomic_json(candidate, attested)
        plan['candidate'] = str(candidate)
        plan['bundle_sha256']['candidate'] = fingerprint(attested)
        declaration = {
            'phase': 'attested', 'request_signature': requested['signature'],
            'roll_id': settings['roll_id'], 'state': plan['state'],
            'from_identity': args.from_identity, 'to_identity': args.to_identity,
            'from_probe_identity': evidence['baseline']['identity'], 'to_probe_identity': evidence['candidate']['identity'],
            'approval': args.approval, 'operator': args.operator, 'observed_at_utc': datetime.now(UTC).isoformat(),
            'from_pin_hashes': expected['baseline'], 'to_pin_hashes': expected['candidate'],
            'bundle_sha256': plan['bundle_sha256'], 'marker_sha256': dr.digest_file(marker), 'attestation': proof,
        }
        envelope = dr.declare_pin_transition(Path(settings['journal_directory']), key, declaration)
        settings['signature'] = envelope['signature']
        dr.atomic_json(plan_path, plan)
    except BaseException:  # noqa: BLE001 -- durable recovery survives attestation failure/interrupt
        baseline.rollback(Budgets(**plan.get('budgets', {})).local)
        baseline.record('ROLLED_BACK', plan['attestation_running_roles'], reason='pin_transition_attestation_failed')
        raise
    baseline.rollback(Budgets(**plan.get('budgets', {})).local)
    return plan


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=('seal', 'roll', 'recover', 'pin-transition'))
    parser.add_argument('--plan', type=Path, required=True)
    parser.add_argument('--from', dest='from_identity')
    parser.add_argument('--to', dest='to_identity')
    parser.add_argument('--approval')
    parser.add_argument('--operator')
    parser.add_argument('--require-upstream-ready', action='store_true',
                        help='require fresh ready upstream before mutation (e.g. canary enablement)')
    parser.add_argument('--strict-probe-timeout', type=float,
                        help='expired-permit/local refusal adapter deadline in seconds (default: 10)')
    args = parser.parse_args(argv)
    try:
        plan = json.loads(args.plan.read_text())
        if args.action == 'seal':
            if plan.get('pin_transition'):
                configs = {name: json.loads(Path(plan[name]).read_bytes()) for name in ('baseline', 'candidate')}
                declared_transition(plan, configs)
            elif plan.get('mode') == 'config-only':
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
        if state.exists() and args.action in {'roll', 'pin-transition'}:
            raise Refused('state_exists_use_new_roll_id')
        with dr.coordination_lock(Path(plan['backup_root'])):
            if state.exists() and args.action in {'roll', 'pin-transition'}:
                raise Refused('state_exists_use_new_roll_id')
            # An isolated, private directory; resolved env may contain secrets.
            with tempfile.TemporaryDirectory(prefix='rag-roll-', dir=plan['scratch_root']) as temporary:
                if args.action == 'pin-transition':
                    plan = prepare_pin_transition(plan, args.plan, args, Path(temporary))
                backend = ComposeBackend(plan, state, Path(temporary), recovery=args.action == 'recover')
                result = roll(backend, budgets, require_upstream_ready=args.require_upstream_ready) if args.action in {'roll', 'pin-transition'} else recover(backend, budgets)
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
