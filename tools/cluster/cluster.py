#!/usr/bin/env python3
"""Explicit-context k3d/k3s orchestration. Nothing runs on import or during render."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import time

import yaml

ROOT = Path(__file__).resolve().parents[2]
K8S = ROOT / 'infrastructure/k8s'
K3S_IMAGE = 'rancher/k3s:v1.33.6-k3s1'
APP_IMAGE = 'rag-assistant-app:2026.11.25-45893d4f2147'
GATEWAY_IMAGE = 'rag-assistant-gateway:2026.11.25-45893d4f2147'
APP_NAMES = ('api','dispatcher','raven-inbox','library-worker','gateway','gateway-capacity','queue-metrics','certificate-metrics')
DATA_NAMES = ('mariadb-rag','redis','auth-replay','qdrant')


class GateError(RuntimeError):
    """Only a non-sensitive gate name is surfaced to operators."""


def run(command, *, payload=None, private=False, environ=None):
    result = subprocess.run([str(x) for x in command], input=payload, text=True, capture_output=True, env=environ)
    if result.returncode:
        # Do not echo command arguments, stdout, API responses, logs, or secret-bearing errors.
        raise GateError(str(command[0]) + ': command failed; output suppressed' + (' (private operation)' if private else ''))
    return result.stdout


def need_versions():
    if os.environ.get('CLUSTER_VERSIONS_VERIFIED') != 'yes':
        raise GateError('review observability/versions.lock.md; set CLUSTER_VERSIONS_VERIFIED=yes after verification')


class Cluster:
    def __init__(self, overlay='local-k3s', state=None):
        if overlay not in {'local-k3s','server-shadow'}:
            raise GateError('only synthetic local/shadow overlays are supported')
        self.overlay = overlay
        self.namespace = 'rag-shadow' if overlay == 'server-shadow' else 'rag-assistant'
        self.name = 'rag-local'
        self.state = Path(state or os.environ.get('CLUSTER_STATE_DIR', Path.home() / '.local/state/rag-cluster'))
        self.kubeconfig = self.state / ('shadow.kubeconfig' if overlay == 'server-shadow' else 'local.kubeconfig')
        self.context = os.environ.get('SHADOW_CONTEXT', 'default') if overlay == 'server-shadow' else 'k3d-rag-local'
        self._docs = None

    def guard(self):
        if self.overlay == 'server-shadow' and os.environ.get('OWNER_APPROVED_SERVER_SHADOW') != 'YES':
            raise GateError('server-shadow requires explicit owner authorization, backup and maintenance handoff')
        if not self.kubeconfig.is_file() or self.kubeconfig.is_symlink() or self.kubeconfig.stat().st_mode & 0o077:
            raise GateError('dedicated kubeconfig missing or not mode 0600')
        config = yaml.safe_load(self.kubeconfig.read_text())
        contexts = {x['name']:x['context'] for x in config.get('contexts',[])}
        if self.context not in contexts:
            raise GateError('dedicated context missing')
        selected = contexts[self.context]['cluster']
        server = next(x['cluster']['server'] for x in config['clusters'] if x['name']==selected)
        from urllib.parse import urlsplit
        import ipaddress
        host = urlsplit(server).hostname
        if self.overlay == 'local-k3s':
            if host not in {'127.0.0.1','localhost','::1'}:
                raise GateError('local context must use loopback API')
        elif host != '127.0.0.1' and ipaddress.ip_address(host) not in ipaddress.ip_network('100.64.0.0/10'):
            raise GateError('shadow API must be loopback or tailnet')

    def kubectl(self, *args, payload=None, private=False):
        self.guard()
        return run(['kubectl','--kubeconfig',self.kubeconfig,'--context',self.context,*args],payload=payload,private=private)

    def docs(self):
        if self._docs is None:
            rendered = run(['kubectl','kustomize','--enable-helm',K8S/'overlays'/self.overlay])
            documents = [d for d in yaml.safe_load_all(rendered) if d]
            if self.overlay == 'server-shadow':
                import ipaddress
                address=os.environ.get('SHADOW_API_IP','')
                if not address or ipaddress.ip_address(address) not in ipaddress.ip_network('100.64.0.0/10'):
                    raise GateError('SHADOW_API_IP must be the reviewed server tailnet IPv4')
                policy=next(d for d in documents if d['kind']=='NetworkPolicy' and d['metadata']['name']=='allow-gateway-capacity-api')
                policy['spec']['egress'][0]['to'][1]['ipBlock']['cidr']=address+'/32'
            self._docs = documents
        return self._docs

    def apply(self, documents, private=False):
        if documents:
            self.kubectl('apply','--server-side','--field-manager=rag-cluster','-f','-',
                         payload=yaml.safe_dump_all(documents),private=private)

    def wait_rollout(self, kind, name, namespace=None):
        try:
            self.kubectl('-n',namespace or self.namespace,'rollout','status',kind+'/'+name,'--timeout=600s')
        except GateError:
            raise GateError('rollout not Ready: '+(namespace or self.namespace)+'/'+kind+'/'+name) from None

    def apply_named(self, kinds, names=None):
        self.apply([d for d in self.docs() if d['kind'] in kinds and (names is None or d['metadata']['name'] in names)])

    def require_job(self, name):
        self.kubectl('-n',self.namespace,'wait','--for=condition=complete','job/'+name,'--timeout=1800s')
        job = json.loads(self.kubectl('-n',self.namespace,'get','job',name,'-o','json'))
        if job.get('status',{}).get('succeeded',0) < 1:
            raise GateError(name + ' did not succeed')

    def up(self):
        if self.overlay != 'local-k3s':
            raise GateError('server installation is a separate owner-operated handoff')
        need_versions()
        info = json.loads(run(['docker','info','--format','{{json .}}']))
        if info.get('MemTotal',0) < 11 * 1024**3 or info.get('NCPU',0) < 8:
            raise GateError('Docker needs >=11 GiB available and >=8 CPUs (12 GiB/10 CPUs configured)')
        if shutil.disk_usage(ROOT).free < 12 * 1024**3:
            raise GateError('need >=12 GiB free before image imports; 14 GB is a tight local budget')
        clusters = json.loads(run(['k3d','cluster','list','-o','json']))
        if not any(c['name']==self.name for c in clusters):
            # Fixed Docker subnet is part of the reviewed API NetworkPolicy contract.
            if not run(['docker','network','ls','--filter','name=^rag-k3d$','--format','{{.Name}}']).strip():
                run(['docker','network','create','--subnet','172.30.0.0/16','rag-k3d'])
            run(['k3d','cluster','create',self.name,'--servers','1','--agents','2','--image',K3S_IMAGE,
                 '--network','rag-k3d','--api-port','127.0.0.1:6550','--k3s-arg','--disable=traefik,servicelb@server:*',
                 '--kubeconfig-update-default=false','--kubeconfig-switch-context=false','--wait','--timeout','180s'])
        network=json.loads(run(['docker','network','inspect','rag-k3d']))[0]
        if [item.get('Subnet') for item in network.get('IPAM',{}).get('Config',[])] != ['172.30.0.0/16']:
            raise GateError('dedicated Docker network differs from reviewed API allowlist')
        inventory = next(c for c in json.loads(run(['k3d','cluster','list','-o','json'])) if c['name']==self.name)
        if inventory.get('serversCount') != 1 or inventory.get('agentsCount') != 2:
            raise GateError('existing cluster does not have one server and two agents')
        self.state.mkdir(parents=True,exist_ok=True,mode=0o700)
        os.chmod(self.state,0o700)
        content = run(['k3d','kubeconfig','get',self.name],private=True)
        if self.kubeconfig.is_symlink():
            raise GateError('refusing to overwrite symlinked kubeconfig')
        fd = os.open(self.kubeconfig,os.O_WRONLY|os.O_CREAT|os.O_TRUNC|getattr(os,'O_NOFOLLOW',0),0o600)
        with os.fdopen(fd,'w') as target:
            target.write(content)
        self.kubectl('label','node','k3d-rag-local-server-0','rag.bdc/local-storage=true','--overwrite')
        nodes = json.loads(self.kubectl('get','nodes','-o','json'))['items']
        if any(n['status']['nodeInfo']['kubeletVersion'] != 'v1.33.6+k3s1' for n in nodes):
            raise GateError('existing cluster k3s version differs from lock')
        for image in (APP_IMAGE,GATEWAY_IMAGE):
            run(['docker','image','inspect',image])
            run(['k3d','image','import','--cluster',self.name,image])
        self.kubectl('wait','--for=condition=Ready','nodes','--all','--timeout=300s')

    def provision_secrets(self):
        from local_secrets import documents, load_or_create
        self.apply(documents(load_or_create(self.state,self.namespace),self.namespace),private=True)

    def platform(self):
        need_versions()
        from sync_fakes import sync
        sync()
        self._docs = None
        self.apply_named({'Namespace','CustomResourceDefinition'})
        self.apply_named({'ResourceQuota'})
        # Dedicated namespace and secrets precede Grafana/Prometheus chart startup.
        self.provision_secrets()
        # CRDs before chart/operator reconciliation. Charts and versions come only from the render.
        charts = [d for d in self.docs() if d['kind']=='HelmChart']
        for chart in charts:
            spec = chart['spec']
            crds = run(['helm','show','crds',spec['chart'],'--repo',spec['repo'],'--version',spec['version']])
            self.apply([d for d in yaml.safe_load_all(crds) if d])
        self.kubectl('wait','--for=condition=Established','crd/gatewaycapacities.k8s.bdc.internal','--timeout=120s')
        self.apply(charts)
        deadline = time.monotonic()+900
        for chart in charts:
            spec=chart['spec'];name=chart['metadata']['name']
            while True:
                result = subprocess.run(['helm','--kubeconfig',str(self.kubeconfig),'--kube-context',self.context,
                                         'status',name,'-n',spec['targetNamespace'],'-o','json'],text=True,capture_output=True)
                if result.returncode==0 and json.loads(result.stdout).get('info',{}).get('status')=='deployed':
                    break
                if time.monotonic()>deadline:
                    raise GateError('Helm release not Ready: '+name)
                time.sleep(5)
            self.kubectl('-n',spec['targetNamespace'],'wait','--for=condition=Ready','pod',
                         '-l','app.kubernetes.io/instance='+name,'--timeout=600s')
        for crd in ['servicemonitors.monitoring.coreos.com','prometheusrules.monitoring.coreos.com','scaledobjects.keda.sh']:
            self.kubectl('wait','--for=condition=Established','crd/'+crd,'--timeout=120s')
        # Helm status is necessary but not sufficient; check Prometheus reconciliation itself.
        self.kubectl('-n','monitoring','wait','--for=condition=Available','prometheus','--all','--timeout=600s')
        self.apply_named({'ConfigMap','ServiceMonitor','PodMonitor','PrometheusRule'},
                         {d['metadata']['name'] for d in self.docs() if d['metadata'].get('namespace')=='monitoring'})

    def data(self):
        # Apply dependencies, not application Deployments/Jobs/scalers.
        self.apply([d for d in self.docs() if d['kind'] in {'Namespace','ConfigMap','ServiceAccount','Role','RoleBinding','Lease','PriorityClass','NetworkPolicy','StorageClass','CSIDriver','Service','PersistentVolumeClaim','PodDisruptionBudget'}])
        self.provision_secrets()
        self.apply_named({'Deployment'},{'nfs-server'})
        self.wait_rollout('deployment','nfs-server','rag-storage')
        self.apply_named({'StatefulSet'})
        for name in DATA_NAMES:
            self.wait_rollout('statefulset',name)
        self.kubectl('-n',self.namespace,'wait','--for=jsonpath={.status.phase}=Bound','pvc','--all','--timeout=300s')
        self.apply_named({'Deployment'},{'fake-frappe','fake-modal'})
        for name in ('fake-frappe','fake-modal'):
            self.wait_rollout('deployment',name)

    def job(self,name):
        # A completed Job with the same spec is a reusable idempotent gate.
        job=next(d for d in self.docs() if d['kind']=='Job' and d['metadata']['name']==name)
        digest=hashlib.sha256(yaml.safe_dump(job['spec']).encode()).hexdigest()
        previous=self.kubectl('-n',self.namespace,'get','job',name,'--ignore-not-found','-o','json')
        if previous:
            previous=json.loads(previous)
            if previous['metadata'].get('annotations',{}).get('rag.bdc/spec-sha256')==digest and previous.get('status',{}).get('succeeded',0)>0:
                return
            self.kubectl('-n',self.namespace,'delete','job',name,'--wait=true')
        job['metadata'].setdefault('annotations',{})['rag.bdc/spec-sha256']=digest
        self.apply([job]);self.require_job(name)

    def app(self):
        self.require_job('migrate');self.require_job('qdrant-init')
        if any('LOAD_PLACEHOLDER' in p.read_text() for p in (K8S/'components/local/fakes').glob('*.py')):
            raise GateError('LOAD fake placeholders cannot start the application')
        # Tokenizer is an existing reviewed public artifact, copied as an ordinary file into RWX.
        tokenizer=os.environ.get('TOKENIZER_FILE','')
        path=Path(tokenizer)
        if not tokenizer or not path.is_file() or path.is_symlink() or hashlib.sha256(path.read_bytes()).hexdigest()!='21106b6d7dab2952c1d496fb21d5dc9db75c28ed361a05f5020bbba27810dd08':
            raise GateError('TOKENIZER_FILE must be the existing reviewed bge-m3 tokenizer (no download performed)')
        self.tokenizer(path)
        self.apply_named({'GatewayCapacity','Deployment','CronJob','ServiceMonitor','PodMonitor','PrometheusRule','HorizontalPodAutoscaler','ScaledObject','TriggerAuthentication'})
        for name in APP_NAMES:
            # KEDA may legitimately scale library-worker to zero; status still verifies observed generation.
            self.wait_rollout('deployment',name)

    def tokenizer(self,path):
        base=next(d for d in self.docs() if d['kind']=='Job' and d['metadata']['name']=='qdrant-init')
        import copy
        job=copy.deepcopy(base);job['metadata']={'name':'tokenizer-seed','namespace':self.namespace}
        job['spec']['template']['spec']['volumes']=[{'name':'tmp','emptyDir':{}},{'name':'public','persistentVolumeClaim':{'claimName':'rag-public-tokenizer'}}]
        c=job['spec']['template']['spec']['containers'][0]
        c.pop('env',None);c.pop('envFrom',None)
        c['volumeMounts']=[{'name':'tmp','mountPath':'/tmp'},{'name':'public','mountPath':'/public'}]
        c['command']=['python','-c','import time; time.sleep(600)']
        self.kubectl('-n',self.namespace,'delete','job','tokenizer-seed','--ignore-not-found','--wait=true')
        self.apply([job])
        self.kubectl('-n',self.namespace,'wait','--for=condition=Ready','pod','-l','job-name=tokenizer-seed','--timeout=300s')
        pod=json.loads(self.kubectl('-n',self.namespace,'get','pods','-l','job-name=tokenizer-seed','-o','json'))['items'][0]['metadata']['name']
        # kubectl cp requires tar in the reviewed application image; errors are explicit.
        self.kubectl('-n',self.namespace,'cp',str(path),pod+':/public/bge-m3-tokenizer.json')
        self.kubectl('-n',self.namespace,'delete','job','tokenizer-seed','--wait=true')

    def smoke(self):
        self.require_job('migrate');self.require_job('qdrant-init')
        for name in APP_NAMES:
            self.wait_rollout('deployment',name)
        # Private network probe uses existing application Python, CA and authenticated metrics token.
        self.kubectl('-n',self.namespace,'exec','deployment/api','--','python','-c',
                     'import urllib.request,ssl; from pathlib import Path; c=ssl.create_default_context(cafile="/run/rag-secrets/ca-bundle.pem"); assert urllib.request.urlopen("https://localhost:8443/healthz",context=c,timeout=10).status==200; t=Path("/run/rag-secrets/metrics-token").read_text().strip(); r=urllib.request.Request("http://localhost:9108/metrics",headers={"Authorization":"Bearer "+t}); assert urllib.request.urlopen(r,timeout=10).status==200',private=True)
        command=os.environ.get('K6_CLUSTER_COMMAND')
        if not command:
            raise GateError('set K6_CLUSTER_COMMAND to merged LOAD cluster smoke/contract runner; rollout alone is not a smoke pass')
        # A local operator-supplied executable, never shell-evaluated command text.
        executable=Path(command)
        if not executable.is_file() or not os.access(executable,os.X_OK):
            raise GateError('K6_CLUSTER_COMMAND must name an executable wrapper (no shell command strings)')
        run([executable],private=True,environ={**os.environ,'KUBECONFIG':str(self.kubeconfig),'RAG_CLUSTER_CONTEXT':self.context,'RAG_CLUSTER_NAMESPACE':self.namespace,'RAG_LOAD_TARGET':'cluster','RAG_ALLOW_REAL_STUDENTS':'false'})

    def chaos(self):
        if self.overlay!='local-k3s':
            raise GateError('chaos is restricted to disposable k3d')
        self.kubectl('-n',self.namespace,'delete','pods','-l','app.kubernetes.io/name=dispatcher','--wait=true')
        self.wait_rollout('deployment','dispatcher')
        # Bound non-overlapping agent and restore scheduling even when drain fails (PDBs respected).
        node='k3d-rag-local-agent-1'
        try:
            self.kubectl('drain',node,'--ignore-daemonsets','--delete-emptydir-data','--timeout=180s')
        finally:
            self.kubectl('uncordon',node)
        # Abrupt Redis kill is deliberate only in this synthetic namespace.
        self.kubectl('-n',self.namespace,'delete','pod','redis-0','--grace-period=0','--force')
        self.wait_rollout('statefulset','redis');self.smoke()

    def backup(self):
        for mode in ['mariadb','qdrant']:
            name='rag-backup-'+mode+'-manual'
            self.kubectl('-n',self.namespace,'delete','job',name,'--ignore-not-found','--wait=true')
            self.kubectl('-n',self.namespace,'create','job',name,'--from=cronjob/rag-backup-'+mode)
            self.require_job(name)

    def upgrade(self):
        app=os.environ.get('UPGRADE_APP_IMAGE','');gateway=os.environ.get('UPGRADE_GATEWAY_IMAGE','')
        for image in [app,gateway]:
            if not re.fullmatch(r'[a-zA-Z0-9._/-]+(?::[a-zA-Z0-9._-]+|@sha256:[a-f0-9]{64})',image) or image.endswith(':latest'):
                raise GateError('UPGRADE_APP_IMAGE and UPGRADE_GATEWAY_IMAGE must be immutable reviewed references')
        # Fresh successful local backups are the concrete rollback gate, including restore verification receipt.
        receipt=self.state/'restore-verified.json'
        if not receipt.is_file() or time.time()-receipt.stat().st_mtime>86400:
            raise GateError('fresh restore-verified.json receipt required before migration/upgrade')
        verify_restore_receipt(receipt,self.namespace)
        self.backup()
        self.guard()
        previous=[]
        for name in APP_NAMES:
            deployment=json.loads(self.kubectl('-n',self.namespace,'get','deployment',name,'-o','json'))
            previous.append(deployment)
        (self.state/'rollback.json').write_text(json.dumps(previous))
        if self.overlay=='local-k3s':
            for image in [app,gateway]:
                run(['docker','image','inspect',image]);run(['k3d','image','import','--cluster',self.name,image])
        for d in self.docs():
            if d['kind'] in {'Deployment','Job','CronJob'} and d['metadata'].get('namespace')==self.namespace:
                pod=d['spec']['jobTemplate']['spec']['template']['spec'] if d['kind']=='CronJob' else d['spec']['template']['spec']
                for c in pod['containers']+pod.get('initContainers',[]):
                    if c['image'].startswith('rag-assistant-app:'):c['image']=app
                    elif c['image'].startswith('rag-assistant-gateway:'):c['image']=gateway
        self.job('migrate');self.job('qdrant-init')
        self.apply_named({'Deployment'},set(APP_NAMES))
        for name in APP_NAMES:self.wait_rollout('deployment',name)
        self.smoke()

    def rollback(self):
        path=self.state/'rollback.json'
        if not path.is_file():raise GateError('no recorded upgrade deployment snapshot')
        verify_restore_receipt(self.state/'restore-verified.json',self.namespace)
        previous=json.loads(path.read_text())
        for deployment in previous:
            if deployment['metadata'].get('namespace')!=self.namespace:raise GateError('rollback namespace mismatch')
            name=deployment['metadata']['name']
            pod=deployment['spec']['template']['spec']
            images=[c['name']+'='+c['image'] for c in pod['containers']+pod.get('initContainers',[])]
            self.kubectl('-n',self.namespace,'set','image','deployment/'+name,*images)
            self.wait_rollout('deployment',name)
        # Database downgrades are never implicit: receipt must attest old-image compatibility.
        self.smoke()

    def down(self):
        if self.overlay!='local-k3s':raise GateError('server rollback must follow owner-operated handoff')
        present=json.loads(run(['k3d','cluster','list','-o','json']))
        if any(c['name']==self.name for c in present):
            run(['k3d','cluster','delete',self.name])
        clusters=json.loads(run(['k3d','cluster','list','-o','json']))
        if any(c['name']==self.name for c in clusters):raise GateError('cluster still present')
        self.kubeconfig.unlink(missing_ok=True)
        # Retain the private secret bundle and backup receipts; never touch rag-loadtest.


def verify_restore_receipt(path,namespace):
    value=json.loads(path.read_text())
    if value.get('namespace')!=namespace or value.get('restore_passed') is not True or value.get('old_image_schema_compatible') is not True or not value.get('backup_id') or time.time()-path.stat().st_mtime>86400:
        raise GateError('fresh restore receipt must prove namespace, backup restoration and old-image schema compatibility')


def main(argv=None):
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('step',choices=['cluster-up','platform','secrets','data','migrate','qdrant-init','app','smoke','chaos','backup','upgrade','rollback','cluster-down'])
    parser.add_argument('--overlay',default='local-k3s',choices=['local-k3s','server-shadow'])
    args=parser.parse_args(argv)
    cluster=Cluster(args.overlay)
    try:
        if args.step=='cluster-up':cluster.up()
        elif args.step=='cluster-down':cluster.down()
        elif args.step in {'migrate','qdrant-init'}:cluster.job(args.step)
        elif args.step=='secrets':cluster.provision_secrets()
        else:getattr(cluster,args.step)()
    except (GateError,OSError,ValueError,KeyError,StopIteration):
        # Gate names are safe; arbitrary exceptions may include credentials and are suppressed.
        error=sys.exc_info()[1]
        print('CLUSTER '+args.step+': FAIL: '+(str(error) if isinstance(error,GateError) else 'invalid state or failed dependency; details suppressed'),file=sys.stderr)
        return 1
    print('CLUSTER '+args.step+': PASS')
    return 0


if __name__=='__main__':
    raise SystemExit(main())
