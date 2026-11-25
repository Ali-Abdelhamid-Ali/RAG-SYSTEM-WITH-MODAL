#!/usr/bin/env python3
"""Bounded startup of PREPROVISIONED owned containers only. No init/migrate/create."""
from __future__ import annotations
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import pwd
import stat
import subprocess
import sys
import time
import uuid

STACK_SERVICES = {"api", "dispatcher", "raven-inbox", "library-worker", "gateway", "mariadb-rag", "redis", "auth-replay", "qdrant", "keys-init", "originals-init", "qdrant-init", "migrate"}
RUNNING_STACK = STACK_SERVICES - {"keys-init", "originals-init", "qdrant-init", "migrate"}
VOLUMES = {"rag-assistant-" + v for v in ("mariadb-data", "redis-data", "auth-replay-data", "qdrant-data", "qdrant-snapshots", "library-originals", "lms-sync-reports", "mobile-images", "app-secrets", "api-tls", "gateway-secrets")}
NETWORKS = {"rag-assistant-backend", "rag-assistant-egress"}
INSPECT = '[{{json .Id}},{{json .Image}},{{json .State.Running}},{{json .State.ExitCode}},{{if .State.Health}}{{json .State.Health.Status}}{{else}}null{{end}},{{json (index .Config.Labels "com.docker.compose.project")}},{{json (index .Config.Labels "com.docker.compose.service")}},{{json .HostConfig.RestartPolicy.Name}},{{json .HostConfig.PortBindings}},{{json .HostConfig.NetworkMode}},{{json .HostConfig.Privileged}},{{json .NetworkSettings.Networks}},{{json .Mounts}}]'


def command(argv: list[str], timeout: int = 20) -> subprocess.CompletedProcess:
    return subprocess.run(argv, text=True, capture_output=True, check=False, timeout=timeout)


def require(result: subprocess.CompletedProcess) -> str:
    if result.returncode: raise ValueError("owned operation failed; raw output suppressed")
    return result.stdout


OPS_ROOT = Path('/opt/rag-owned-lifecycle')
PROJECT_ROOTS = (Path('/opt/rag-assistant'), Path('/opt/rag-bridge-replay'))


def ragsvc_ids():
    account=pwd.getpwnam('ragsvc')
    if account.pw_uid<=0 or account.pw_gid<=0 or account.pw_dir!='/opt/rag-assistant': raise ValueError('dedicated existing ragsvc account required')
    return account.pw_uid,account.pw_gid


def check_ancestors(p, *, project=False, include_leaf=True):
    if not p.is_absolute() or '..' in p.parts: raise ValueError('absolute normalized path required')
    ragsvc_uid,_=ragsvc_ids() if project else (0,0)
    for component in ([p] if include_leaf else [])+list(p.parents):
        if component.is_symlink(): raise ValueError('symlink ancestor refused')
        info=component.stat()
        within_stack=component==PROJECT_ROOTS[0] or PROJECT_ROOTS[0] in component.parents
        allowed={0,ragsvc_uid} if project and within_stack else {0}
        if info.st_uid not in allowed or info.st_mode&0o022: raise ValueError('unsafe ownership or writable ancestor')


def owned_path(name: str, *, directory=False, private=False) -> Path:
    p=Path(name)
    if not (p==OPS_ROOT or OPS_ROOT in p.parents): raise ValueError('root-only ops path required')
    check_ancestors(p)
    if directory != p.is_dir() or (not directory and not p.is_file()): raise ValueError('unexpected path type')
    if private and p.stat().st_mode&0o077: raise ValueError('private ops input required')
    return p


def project_input(name):
    p=Path(name)
    if OPS_ROOT in p.parents: return owned_path(name)
    if not any(r in p.parents for r in PROJECT_ROOTS): raise ValueError('input outside exact owned project roots')
    check_ancestors(p,project=True)
    if not p.is_file(): raise ValueError('input must be a regular file')
    return p


def verify_inputs(project):
    paths=project['compose_files']+project['env_files']
    hashes=project['input_sha256']
    if set(hashes)!=set(paths): raise ValueError('root-plan SHA binding required for every input')
    for name in paths:
        expected=hashes[name]
        if not re.fullmatch('[0-9a-f]{64}',expected): raise ValueError('invalid input SHA')
        path=project_input(name)
        if project['name']=='rag-assistant' and name==project['env_files'][0] and path.stat().st_mode&0o077:
            raise ValueError('first production env file must remain private')
        if hashlib.sha256(path.read_bytes()).hexdigest()!=expected: raise ValueError('project input changed since root approval')


def load_plan(path: Path) -> dict:
    owned_path(str(path), private=True)
    plan = json.loads(path.read_text())
    if set(plan) != {'version', 'projects', 'receipt_directory', 'provisioning_receipt', 'provisioning_receipt_sha256'} or plan['version'] != 1:
        raise ValueError('unexpected plan schema')
    receipt = owned_path(plan['provisioning_receipt'], private=True)
    if hashlib.sha256(receipt.read_bytes()).hexdigest() != plan['provisioning_receipt_sha256']:
        raise ValueError('root-approved provisioning/activation receipt mismatch')
    approval = json.loads(receipt.read_text())
    if approval.get('preprovisioned') is not True or approval.get('migration_head_verified') is not True or approval.get('activation_verified') is not True:
        raise ValueError('root preprovisioning/migration/activation evidence required')
    if [p.get('name') for p in plan['projects']] != ['rag-assistant', 'rag-bridge-replay']:
        raise ValueError('exact owned project order required')
    for project in plan['projects']:
        if set(project) != {'name', 'compose_files', 'env_files', 'services', 'expected_image_ids', 'expected_container_ids', 'binds', 'input_sha256'}: raise ValueError('unexpected project schema')
        expected = RUNNING_STACK if project['name'] == 'rag-assistant' else {'replay'}
        all_names = STACK_SERVICES if project['name'] == 'rag-assistant' else {'replay'}
        if len(project['services']) != len(expected) or set(project['services']) != expected: raise ValueError('runtime inventory mismatch')
        if set(project['expected_image_ids']) != all_names or any(not re.fullmatch(r'sha256:[0-9a-f]{64}', v) for v in project['expected_image_ids'].values()):
            raise ValueError('exact approved image IDs for every owned service required')
        if not expected <= set(project['expected_container_ids']) <= all_names or any(not re.fullmatch(r'[0-9a-f]{64}',v) for v in project['expected_container_ids'].values()):
            raise ValueError('explicit approved preprovisioned container IDs required')
        if set(project['binds']) != set(project['expected_container_ids']): raise ValueError('exact per-container approved bind policy required')
        if not project['compose_files'] or len(set(project['compose_files'])) != len(project['compose_files']): raise ValueError('explicit ordered compose inputs required')
        env_files=project['env_files']
        if not isinstance(env_files,list) or len(set(env_files))!=len(env_files): raise ValueError('ordered unique env files required')
        if project['name']=='rag-assistant':
            if len(env_files)<2 or [Path(f).name for f in env_files[:2]]!=['.env.production','release.env']: raise ValueError('production env then release env required')
        elif env_files: raise ValueError('replay has no env files')
        verify_inputs(project)
    owned_path(plan['receipt_directory'], directory=True, private=True)
    return plan


def compose_prefix(project: dict) -> list[str]:
    verify_inputs(project)
    argv = ['docker', 'compose', '--project-name', project['name']]
    for value in project['env_files']: argv += ['--env-file', value]
    for name in project['compose_files']: argv += ['-f', name]
    return argv


def validate_compose(doc: dict, project: str) -> None:
    expected = STACK_SERVICES if project == 'rag-assistant' else {'replay'}
    if doc.get('name') != project or set(doc.get('services', {})) != expected: raise ValueError('service inventory mismatch')
    for name, service in doc['services'].items():
        if service.get('restart') != 'no': raise ValueError('every owned service must restart:no')
        if 'build' in service or service.get('network_mode') not in (None, 'none') or service.get('privileged'): raise ValueError('build/network mode/privileged refused')
        ports = service.get('ports', [])
        if name not in {'api', 'replay'}:
            if ports: raise ValueError('unexpected port')
        else:
            port, target = (8443,8443) if name == 'api' else (16379,6379)
            if len(ports) != 1 or any(ports[0].get(k) != v for k,v in {'host_ip':'100.84.70.7','target':target,'protocol':'tcp'}.items()) or str(ports[0].get('published')) != str(port): raise ValueError('binding mismatch')
    networks = NETWORKS if project == 'rag-assistant' else {'rag-bridge-replay-network'}
    volumes = VOLUMES if project == 'rag-assistant' else {'rag-bridge-replay-data'}
    if {v.get('name') for v in doc.get('networks',{}).values()} != networks: raise ValueError('network namespace mismatch')
    if {v.get('name') for v in doc.get('volumes',{}).values()} != volumes: raise ValueError('volume namespace mismatch')
    for network in doc.get('networks',{}).values():
        opts = network.get('driver_opts',{})
        if network.get('external') or network.get('enable_ipv6') or any(('gateway_mode' in k and v != 'nat') or ('trusted_host_interfaces' in k and v) for k,v in opts.items()): raise ValueError('external/direct/IPv6 network refused')
    for volume in doc.get('volumes',{}).values():
        if volume.get('external') or volume.get('driver_opts'): raise ValueError('external volume driver refused')


def validate_binds(actual, approved):
    if len(actual) != len(approved): raise ValueError('runtime bind count mismatch')
    expected = {(p['source'],p['target']):p for p in approved}
    if len(expected)!=len(approved): raise ValueError('duplicate approved bind')
    for mount in actual:
        policy=expected.get((mount['Source'],mount['Destination']))
        if policy is None or set(policy)!={'source','target','uid','gid','mode','read_only'} or type(policy['read_only']) is not bool or mount.get('RW') is not (not policy['read_only']): raise ValueError('bind identity/access mismatch')
        p=Path(mount['Source'])
        roots=(Path('/opt/rag-assistant'),Path('/opt/rag-bridge-replay'))
        if not p.is_absolute() or '..' in p.parts or not any(r in p.parents for r in roots): raise ValueError('bind outside owned roots')
        check_ancestors(p,project=True,include_leaf=False)
        if p.is_symlink(): raise ValueError('symlink bind leaf refused')
        info=p.stat()
        if info.st_uid!=policy['uid'] or info.st_gid!=policy['gid'] or stat.S_IMODE(info.st_mode)!=int(policy['mode'],8) or info.st_mode&0o022: raise ValueError('approved bind ownership/mode mismatch')


def assert_runtime(project: dict, *, healthy=True, stopped=False, stopped_services=None) -> list[dict]:
    ids = list(project['expected_container_ids'].values())
    actual_ids = require(command(compose_prefix(project) + ['ps','--all','--quiet'])).split()
    if set(actual_ids) != set(ids): raise ValueError('preprovisioned exact container inventory changed')
    output = require(command(['docker','inspect','--format',INSPECT,*ids]))
    records=[]; seen=set()
    for line in output.splitlines():
        values=json.loads(line)
        cid,image,running,exitcode,health,owner,service,restart,bindings,mode,privileged,networks,mounts=values
        expected = STACK_SERVICES if project['name']=='rag-assistant' else {'replay'}
        if owner != project['name'] or service not in expected or service in seen or cid != project['expected_container_ids'].get(service): raise ValueError('runtime ownership mismatch')
        seen.add(service)
        if image != project['expected_image_ids'][service] or restart != 'no' or privileged or mode not in ('none', *NETWORKS, 'rag-bridge-replay-network'):
            raise ValueError('image/restart/network/privileged mismatch')
        if service in {'api','replay'}:
            target,published=('8443/tcp','8443') if service=='api' else ('6379/tcp','16379')
            if bindings != {target:[{'HostIp':'100.84.70.7','HostPort':published}]}: raise ValueError('actual binding mismatch')
        elif bindings: raise ValueError('unexpected actual binding')
        allowed_nets=NETWORKS if project['name']=='rag-assistant' else {'rag-bridge-replay-network'}
        if set(networks or {})-allowed_nets: raise ValueError('runtime network namespace mismatch')
        allowed_vols=VOLUMES if project['name']=='rag-assistant' else {'rag-bridge-replay-data'}
        actual_binds = [m for m in mounts or [] if m.get('Type')=='bind']
        validate_binds(actual_binds, project['binds'][service])
        for mount in mounts or []:
            if mount.get('Type')=='volume' and mount.get('Name') not in allowed_vols: raise ValueError('runtime volume namespace mismatch')
            if mount.get('Type') not in ('volume','bind','tmpfs'): raise ValueError('unexpected runtime mount type')
        if service not in project['services'] and (running or exitcode != 0): raise ValueError('oneshot must be completed/stopped')
        if stopped and running and (stopped_services is None or service in stopped_services): raise ValueError('owned container still running')
        if healthy and service in project['services'] and (not running or health != 'healthy'): raise ValueError('owned runtime not healthy')
        records.append({'container_id':cid,'image_id':image,'service':service,'restart':'no','running':running,'health':health})
    if not set(project['services']) <= seen: raise ValueError('preprovisioned runtime incomplete')
    return records


def host_preflight():
    for service in ('docker.service','tailscaled.service'): require(command(['systemctl','is-active','--quiet',service]))
    addr=json.loads(require(command(['ip','-j','address','show','dev','tailscale0'])))
    if not any(a.get('local')=='100.84.70.7' for link in addr for a in link.get('addr_info',[])): raise ValueError('approved tailnet IP absent')
    pid=require(command(['systemctl','show','docker.service','--property=MainPID','--value'])).strip()
    if not pid.isdecimal() or int(pid)<=0: raise ValueError('Docker daemon PID absent')
    args=Path('/proc',pid,'cmdline').read_bytes().split(b'\x00')
    if any(b'allow-direct-routing' in a for a in args): raise ValueError('daemon direct routing flag refused')
    conf=Path('/etc/docker/daemon.json')
    for i,arg in enumerate(args):
        if arg.startswith(b'--config-file='): conf=Path(os.fsdecode(arg.split(b'=',1)[1]))
        elif arg==b'--config-file': conf=Path(os.fsdecode(args[i+1]))
    config=json.loads(conf.read_text()) if conf.exists() else {}
    if config.get('allow-direct-routing',False) is not False or config.get('iptables',True) is not True or config.get('firewall-backend','iptables')!='iptables' or config.get('live-restore') is not True:
        raise ValueError('daemon network/live-restore preflight refused')


def library_gate(image: str):
    for marker,path in [('def require_library_deployment_environment','/app/scr/integrations/library_access.py'),('require_library_deployment_environment()','/app/scr/integrations/raven_job_service.py')]:
        name='rag-owned-gate-'+uuid.uuid4().hex
        try:
            require(command(['docker','run','--rm','--name',name,'--pull','never','--network','none','--read-only','--entrypoint','grep',image,'-qF',marker,path],timeout=30))
        finally:
            # Bounded cleanup of our unique name only, never a shared container.
            command(['docker','rm','--force',name],timeout=10)


def stop_owned(plan):
    # Each exact approved ID is independently validated; aggregate every failure.
    failures=[]
    for project in plan['projects']:
        groups=[['api','dispatcher','raven-inbox','library-worker'],['gateway'],['mariadb-rag','redis','auth-replay','qdrant']] if project['name']=='rag-assistant' else [['replay']]
        for services in groups:
            for service in services:
                cid=project['expected_container_ids'][service]
                try:
                    row=json.loads(require(command(['docker','inspect','--format',INSPECT,cid])))
                    if row[0]!=cid or row[5]!=project['name'] or row[6]!=service or row[1]!=project['expected_image_ids'][service]: raise ValueError('approved stop identity mismatch')
                    require(command(['docker','stop','--time','30',cid],timeout=45))
                except (ValueError,OSError,subprocess.TimeoutExpired,json.JSONDecodeError,KeyError,TypeError): failures.append('stop')
                try:
                    row=json.loads(require(command(['docker','inspect','--format',INSPECT,cid])))
                    if row[0]!=cid or row[5]!=project['name'] or row[6]!=service or row[2] is not False: raise ValueError('stop verification failed')
                except (ValueError,OSError,subprocess.TimeoutExpired,json.JSONDecodeError,KeyError,TypeError): failures.append('verify')
    if failures: raise ValueError('bounded owned stop incomplete; guard retained')


def start_preprovisioned(plan, guard):
    def check_guard(): require(command([sys.executable,str(guard),'check']))
    for project in reversed(plan['projects']):
        groups=[['replay']] if project['name']=='rag-bridge-replay' else [['mariadb-rag','redis','auth-replay','qdrant'],['gateway'],['api'],['dispatcher','raven-inbox','library-worker']]
        for services in groups:
            if 'api' in services: library_gate(project['expected_image_ids']['api'])
            check_guard()
            assert_runtime(project,healthy=False)
            ids=[project['expected_container_ids'][name] for name in services]
            require(command(['docker','start',*ids],timeout=60))
            deadline=time.monotonic()+90
            while True:
                try:
                    records=assert_runtime(project,healthy=False)
                    if any(not r['running'] or r['health']!='healthy' for r in records if r['service'] in services): raise ValueError('not healthy yet')
                    break
                except ValueError:
                    if time.monotonic()>=deadline: raise ValueError('bounded health deadline exceeded')
                    time.sleep(1)
        assert_runtime(project)
        if project['name']=='rag-bridge-replay': require(command([sys.executable,str(Path(__file__).with_name('owned_replay_health.py'))]))

def save_receipt(plan, action, receipts):
    files=[{'path':f,'sha256':hashlib.sha256(Path(f).read_bytes()).hexdigest()} for p in plan['projects'] for f in p['compose_files']]
    destination=Path(plan['receipt_directory'])/f'owned-stack-{action}-{time.time_ns()}.json'
    fd=os.open(destination,os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600)
    with os.fdopen(fd,'w') as stream: json.dump({'action':action,'compose_files_in_order':files,'containers':receipts},stream,indent=2);stream.write('\n')

def main() -> int:
    parser=argparse.ArgumentParser(description=__doc__); parser.add_argument('action',choices=('preflight','up','verify','stop')); parser.add_argument('--plan',type=Path,required=True); args=parser.parse_args()
    if os.geteuid()!=0: raise ValueError('root required')
    plan=load_plan(args.plan); guard=Path(__file__).with_name('owned_port_guard.py'); receipts=[]
    def check_guard(): require(command([sys.executable,str(guard),'check']))
    if args.action!='stop':
        host_preflight();check_guard()
        for project in plan['projects']:
            doc=json.loads(require(command(compose_prefix(project)+['config','--format','json'])))
            validate_compose(doc,project['name'])
            for service,props in doc['services'].items():
                image_id=json.loads(require(command(['docker','image','inspect','--format','{{json .Id}}',props['image']])))
                if image_id!=project['expected_image_ids'][service]: raise ValueError('approved local image ID mismatch')
            assert_runtime(project,healthy=args.action=='verify')
    if args.action=='up':
        try:
            start_preprovisioned(plan, guard)
            for project in plan['projects']: receipts += assert_runtime(project)
            save_receipt(plan,args.action,receipts)
        except (ValueError, OSError, subprocess.TimeoutExpired, json.JSONDecodeError, KeyError, TypeError):
            stop_owned(plan)
            raise
    elif args.action=='verify':
        for project in plan['projects']: receipts+=assert_runtime(project)
        require(command([sys.executable,str(Path(__file__).with_name('owned_replay_health.py'))]))
    elif args.action=='stop':
        stop_owned(plan)
    if args.action=='verify': save_receipt(plan,args.action,receipts)
    print('owned lifecycle step completed; guard retained');return 0


if __name__=='__main__':
    try: sys.exit(main())
    except (ValueError,OSError,json.JSONDecodeError,KeyError,TypeError,subprocess.TimeoutExpired):
        print('owned lifecycle refused; raw output suppressed; guard retained',file=sys.stderr);sys.exit(1)
