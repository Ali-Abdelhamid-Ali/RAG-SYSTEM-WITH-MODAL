"""Behavior tests: fake subprocess/API boundary only, no Docker daemon or kubeconfig."""
from __future__ import annotations

import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import time

import pytest
import yaml

ROOT=Path(__file__).resolve().parents[3]
TOOLS=ROOT/'tools/cluster'


def module(name,path):
    spec=importlib.util.spec_from_file_location(name,path)
    value=importlib.util.module_from_spec(spec);spec.loader.exec_module(value)
    return value


cluster=module('cluster_operations',TOOLS/'cluster.py')
keys=module('cluster_secret_generation',TOOLS/'local_secrets.py')
fakes=module('cluster_fake_sync',TOOLS/'sync_fakes.py')
preflight=module('cluster_server_preflight',TOOLS/'server/preflight.py')


def test_explicit_context_refuses_ambient_kubeconfig_and_prod(tmp_path,monkeypatch):
    c=cluster.Cluster(state=tmp_path)
    with pytest.raises(cluster.GateError):c.guard()
    c.kubeconfig.write_text(yaml.safe_dump({'contexts':[{'name':c.context,'context':{'cluster':'x'}}],
        'clusters':[{'name':'x','cluster':{'server':'https://production.example:6443'}}]}))
    c.kubeconfig.chmod(0o600)
    with pytest.raises(cluster.GateError,match='loopback'):c.guard()
    with pytest.raises(cluster.GateError):cluster.Cluster('prod',tmp_path)
    shadow=cluster.Cluster('server-shadow',tmp_path)
    with pytest.raises(cluster.GateError,match='owner'):shadow.guard()


def test_commands_do_not_disclose_sensitive_output(monkeypatch,capsys):
    monkeypatch.setattr(cluster.subprocess,'run',lambda *a,**k:subprocess.CompletedProcess(a,1,'PRIVATE_SENTINEL','PRIVATE_SENTINEL'))
    with pytest.raises(cluster.GateError) as error:cluster.run(['kubectl','apply'],private=True)
    assert 'PRIVATE_SENTINEL' not in str(error.value)+str(capsys.readouterr())


def test_migration_failure_blocks_app_before_any_apply(tmp_path,monkeypatch):
    c=cluster.Cluster(state=tmp_path);calls=[]
    def require(name):
        calls.append(name)
        raise cluster.GateError('migration failed')
    monkeypatch.setattr(c,'require_job',require)
    monkeypatch.setattr(c,'apply_named',lambda *a:pytest.fail('application apply before migration gate'))
    with pytest.raises(cluster.GateError):c.app()
    assert calls==['migrate']


def test_job_is_idempotent_and_changed_spec_recreates_before_wait(tmp_path,monkeypatch):
    c=cluster.Cluster(state=tmp_path);calls=[]
    job={'apiVersion':'batch/v1','kind':'Job','metadata':{'name':'migrate','namespace':c.namespace},'spec':{'backoffLimit':1}}
    c._docs=[job]
    monkeypatch.setattr(c,'apply',lambda docs:calls.append(('apply',docs[0]['metadata']['name'])))
    monkeypatch.setattr(c,'require_job',lambda name:calls.append(('wait',name)))
    monkeypatch.setattr(c,'kubectl',lambda *a,**k:'' if 'get' in a else calls.append(('delete','migrate')) or '')
    c.job('migrate')
    assert calls==[('apply','migrate'),('wait','migrate')]
    previous={**job,'status':{'succeeded':1}}
    calls.clear()
    monkeypatch.setattr(c,'kubectl',lambda *a,**k:json.dumps(previous))
    c.job('migrate');assert not calls
    previous['metadata']['annotations']['rag.bdc/spec-sha256']='old'
    monkeypatch.setattr(c,'kubectl',lambda *a,**k:json.dumps(previous) if 'get' in a else calls.append(('delete','migrate')) or '')
    c.job('migrate')
    assert calls==[('delete','migrate'),('apply','migrate'),('wait','migrate')]


def test_chaos_uncordons_when_drain_fails(tmp_path,monkeypatch):
    c=cluster.Cluster(state=tmp_path);calls=[]
    def command(*args,**kwargs):
        calls.append(args)
        if args[0]=='drain':raise cluster.GateError('PDB blocked eviction')
        return ''
    monkeypatch.setattr(c,'kubectl',command)
    monkeypatch.setattr(c,'wait_rollout',lambda *a:None)
    with pytest.raises(cluster.GateError):c.chaos()
    assert ('uncordon','k3d-rag-local-agent-1') in calls
    assert not any('--force' in args for args in calls)


def test_fake_sync_is_atomic_on_missing_source_and_preserves_load(tmp_path):
    sources=tmp_path/'tools/load/fakes';sources.mkdir(parents=True)
    target=tmp_path/'infrastructure/k8s/components/local/fakes';target.mkdir(parents=True)
    for name in ['fake_frappe','fake_modal']:(target/(name+'.py')).write_text('original')
    (sources/'fake_frappe.py').write_text('app = object()\n')
    with pytest.raises(ValueError):fakes.sync(tmp_path)
    assert (target/'fake_frappe.py').read_text()=='original'
    (sources/'fake_modal.py').write_text('app = object()\n')
    before={p.name:p.read_bytes() for p in sources.iterdir()}
    fakes.sync(tmp_path);fakes.sync(tmp_path)
    assert {p.name:p.read_bytes() for p in sources.iterdir()}==before
    assert {p.name:p.read_bytes() for p in target.iterdir()}==before


def test_synthetic_secret_bundle_is_private_persistent_and_namespace_bound(tmp_path,capsys):
    state=tmp_path/'private';first=keys.load_or_create(state,'rag-shadow')
    assert state.stat().st_mode&0o777==0o700
    path=state/'synthetic-secrets-rag-shadow.json'
    assert path.stat().st_mode&0o777==0o600
    assert keys.load_or_create(state,'rag-shadow')==first
    documents=keys.documents(first,'rag-shadow')
    assert {d['metadata']['namespace'] for d in documents}=={'rag-shadow','monitoring'}
    assert all('stringData' not in d for d in documents)
    assert 'rag-shadow.svc.cluster.local' in first['rag-scaler']['mysql-connection']
    assert first['rag-app-env']['DATABASE_URL'].split('@')[1].startswith('mariadb-rag:')
    assert first['rag-gateway-env']['MEDMO_SERVER_URL']=='https://fake-modal:8080'
    assert not capsys.readouterr().out
    path.chmod(0o644)
    with pytest.raises(ValueError):keys.load_or_create(state,'rag-shadow')
    with pytest.raises(ValueError):keys.bundle('university')


def test_preflight_detects_docker_and_tailnet_subnet_conflicts():
    assert preflight.conflicts(['172.18.0.0/16','100.64.0.0/10'])==[]
    assert preflight.conflicts(['10.42.4.0/24'])==['10.42.4.0/24']
    assert preflight.conflicts(['10.0.0.0/8'])==['10.0.0.0/8']
    assert preflight.conflicts(['10.43.0.0/16'])==['10.43.0.0/16']


def test_server_scripts_syntax_and_no_execution_without_approval():
    for name in ['install.sh','rollback.sh']:
        path=TOOLS/'server'/name
        subprocess.run(['bash','-n',str(path)],check=True)
        env={k:v for k,v in os.environ.items() if k!='OWNER_APPROVED_SERVER_SHADOW'}
        result=subprocess.run(['bash',str(path)],env=env,text=True,capture_output=True)
        assert result.returncode!=0
        assert 'authorization' in result.stderr


def test_upgrade_restore_receipt_requires_real_restore_and_schema_compatibility(tmp_path):
    path=tmp_path/'restore-verified.json'
    path.write_text('{}')
    with pytest.raises(cluster.GateError):cluster.verify_restore_receipt(path,'rag-shadow')
    path.write_text(json.dumps({'namespace':'rag-shadow','restore_passed':True,'old_image_schema_compatible':True,'backup_id':'local-copy-001'}))
    cluster.verify_restore_receipt(path,'rag-shadow')
    with pytest.raises(cluster.GateError):cluster.verify_restore_receipt(path,'rag-assistant')
    old=time.time()-90000;os.utime(path,(old,old))
    with pytest.raises(cluster.GateError):cluster.verify_restore_receipt(path,'rag-shadow')


def test_fake_asgi_instrumentation_counts_real_responses_without_user_labels():
    import asyncio
    from prometheus_client import CollectorRegistry, generate_latest
    runner=module('cluster_fake_runner',ROOT/'infrastructure/k8s/components/local/fake_runner.py')
    async def application(scope,receive,send):
        await send({'type':'http.response.start','status':503,'headers':[]})
        await send({'type':'http.response.body','body':b'private-content'})
    registry=CollectorRegistry();wrapped=runner.instrument(application,'fake_modal',registry)
    sent=[]
    async def send(message):sent.append(message)
    asyncio.run(wrapped({'type':'http','method':'POST','path':'/private-student-path'},None,send))
    output=generate_latest(registry).decode()
    assert 'status="503"' in output and 'rag_fake_request_duration_seconds_count' in output
    assert 'private-content' not in output and 'private-student-path' not in output
    assert sent[0]['status']==503


def test_gateway_local_settings_validate_with_tls_upstreams(monkeypatch):
    from scr.gpu_modal.gateway.config import GatewaySettings
    rendered=subprocess.run(['kubectl','kustomize',str(ROOT/'infrastructure/k8s/overlays/local-k3s')],text=True,capture_output=True,check=True)
    docs=list(yaml.safe_load_all(rendered.stdout))
    config=next(d['data'] for d in docs if d['kind']=='ConfigMap' and d['metadata']['name']=='gateway-config')
    values=keys.bundle('rag-assistant')
    with monkeypatch.context() as scoped:
        scoped.setattr(os,'environ',{**config,**values['rag-gateway-env']})
        settings=GatewaySettings.from_env()
    assert settings.environment=='isolated'
    assert settings.medmo_url=='https://fake-modal:8080'
    assert settings.service_auth_site=='fake-frappe'


def test_local_sql_backup_is_consistent_and_refuses_remote_database(tmp_path,monkeypatch):
    import gzip
    import pymysql
    backup=module('cluster_local_backup',ROOT/'infrastructure/k8s/components/local/backup.py')
    monkeypatch.setenv('DATABASE_URL','mysql+pymysql://synthetic:synthetic@mariadb-rag:3306/rag_assistant')
    calls=[]
    class Cursor:
        query=''
        batch=0
        def __enter__(self):return self
        def __exit__(self,*args):pass
        def execute(self,query,*args):self.query=query;calls.append(query)
        def fetchall(self):return [('items',)]
        def fetchone(self):return ('items','CREATE TABLE `items` (`value` TEXT)')
        def fetchmany(self,size):
            self.batch+=1
            return [('synthetic',)] if self.batch==1 else []
    class Connection:
        def cursor(self):return Cursor()
        def literal(self,value):return "'"+value+"'"
        def rollback(self):calls.append('ROLLBACK')
        def close(self):calls.append('CLOSE')
    monkeypatch.setattr(pymysql,'connect',lambda **kwargs:Connection())
    destination=tmp_path/'database.sql.gz';backup.database_backup(destination)
    with gzip.open(destination,'rt') as stream:sql=stream.read()
    assert 'START TRANSACTION WITH CONSISTENT SNAPSHOT' in calls
    assert "INSERT INTO `items` VALUES ('synthetic');" in sql
    assert calls[-2:]==['ROLLBACK','CLOSE']
    monkeypatch.setenv('DATABASE_URL','mysql+pymysql://synthetic:synthetic@university-db:3306/production')
    with pytest.raises(ValueError):backup.database_backup(destination)


def test_shadow_runtime_api_allowlist_is_exact_and_failed_render_is_not_cached(tmp_path,monkeypatch):
    c=cluster.Cluster('server-shadow',tmp_path)
    docs=[{'apiVersion':'networking.k8s.io/v1','kind':'NetworkPolicy','metadata':{'name':'allow-gateway-capacity-api'},
           'spec':{'egress':[{'to':[{'ipBlock':{'cidr':'10.43.0.1/32'}},{'ipBlock':{'cidr':'127.0.0.1/32'}}]}]}}]
    monkeypatch.setattr(cluster,'run',lambda *a,**k:yaml.safe_dump_all(docs))
    monkeypatch.delenv('SHADOW_API_IP',raising=False)
    with pytest.raises(cluster.GateError):c.docs()
    assert c._docs is None
    monkeypatch.setenv('SHADOW_API_IP','100.100.20.30')
    result=c.docs()
    assert result[0]['spec']['egress'][0]['to'][1]['ipBlock']['cidr']=='100.100.20.30/32'


def test_fake_sync_rejects_symlinked_load_source(tmp_path):
    source=tmp_path/'tools/load/fakes';source.mkdir(parents=True)
    outside=tmp_path/'outside.py';outside.write_text('app = object()\n')
    (source/'fake_frappe.py').symlink_to(outside)
    (tmp_path/'infrastructure/k8s/components/local').mkdir(parents=True)
    with pytest.raises(ValueError):fakes.sync(tmp_path)


def test_platform_orders_crds_operators_ready_then_monitoring(tmp_path,monkeypatch):
    from types import SimpleNamespace
    c=cluster.Cluster(state=tmp_path);events=[]
    c._docs=[{'apiVersion':'v1','kind':'Namespace','metadata':{'name':'monitoring'}},
             {'apiVersion':'helm.cattle.io/v1','kind':'HelmChart','metadata':{'name':'candidate','namespace':'kube-system'},
              'spec':{'chart':'candidate','repo':'https://charts.invalid','version':'1.2.3','targetNamespace':'monitoring'}},
             {'apiVersion':'monitoring.coreos.com/v1','kind':'PrometheusRule','metadata':{'name':'rules','namespace':'monitoring'}}]
    # platform re-renders after syncing LOAD; provide the deterministic local render.
    documents=yaml.safe_dump_all(c._docs)
    def fake_run(command,**kwargs):
        if command[:2]==['kubectl','kustomize']:return documents
        assert command[:3]==['helm','show','crds']
        events.append('download-crds')
        return yaml.safe_dump({'apiVersion':'apiextensions.k8s.io/v1','kind':'CustomResourceDefinition','metadata':{'name':'candidate.example'}})
    monkeypatch.setattr(cluster,'run',fake_run)
    monkeypatch.setitem(sys.modules,'sync_fakes',SimpleNamespace(sync=lambda:events.append('sync')))
    monkeypatch.setenv('CLUSTER_VERSIONS_VERIFIED','yes')
    monkeypatch.setattr(c,'provision_secrets',lambda:events.append('private-secrets'))
    monkeypatch.setattr(c,'apply',lambda docs,**kwargs:events.extend(d['kind'] for d in docs))
    def fake_kubectl(*args,**kwargs):
        if 'prometheus' in args:events.append('prometheus-ready')
        return ''
    monkeypatch.setattr(c,'kubectl',fake_kubectl)
    monkeypatch.setattr(cluster.subprocess,'run',lambda *a,**k:subprocess.CompletedProcess(a,0,json.dumps({'info':{'status':'deployed'}}),''))
    c.platform()
    assert events.index('Namespace') < events.index('CustomResourceDefinition') < events.index('HelmChart')
    assert events.index('HelmChart') < events.index('prometheus-ready') < events.index('PrometheusRule')
