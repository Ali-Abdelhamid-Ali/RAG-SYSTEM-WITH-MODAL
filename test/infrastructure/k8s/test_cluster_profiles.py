"""Offline contracts for new synthetic profiles, chart inputs and monitoring artifacts."""
from __future__ import annotations

import json
from pathlib import Path
import subprocess

import pytest
import yaml

from test.infrastructure.k8s.test_manifests import (
    K8S, APP_SERVICES, DATA_SERVICES, NAME, by_kind, workloads,
    test_restricted_context_every_regular_and_init_container as restricted_contract,
    test_no_secret_values_and_modal_is_held_only_by_gateway as secret_contract,
)

PROFILES = ('local-k3s','server-shadow')


def render(profile):
    result=subprocess.run(['kubectl','kustomize','--enable-helm',str(K8S/'overlays'/profile)],
                          capture_output=True,text=True,check=True)
    return [d for d in yaml.safe_load_all(result.stdout) if d]


@pytest.mark.parametrize('profile',PROFILES)
def test_new_profiles_render_isolated_persistent_and_restricted(profile,monkeypatch):
    docs=render(profile)
    namespace='rag-shadow' if profile=='server-shadow' else 'rag-assistant'
    identities=[(d['apiVersion'],d['kind'],d['metadata'].get('namespace'),d['metadata']['name']) for d in docs]
    assert len(set(identities))==len(identities)
    namespaces=by_kind(docs,'Namespace')
    assert set(namespaces)=={namespace,'monitoring','monitoring-nodes','rag-storage'}
    for name,d in namespaces.items():
        expected='privileged' if name in {'monitoring-nodes','rag-storage'} else 'restricted'
        for mode in ['enforce','audit','warn']:
            assert d['metadata']['labels']['pod-security.kubernetes.io/'+mode]==expected
    assert not by_kind(docs,'Secret') and not by_kind(docs,'ExternalSecret')
    assert set(by_kind(docs,'StatefulSet'))==set(DATA_SERVICES)
    for d in by_kind(docs,'StatefulSet').values():
        assert d['metadata']['namespace']==namespace
        for pvc in d['spec']['volumeClaimTemplates']:
            assert pvc['spec']['storageClassName']=='local-path'
            assert pvc['spec']['accessModes']==['ReadWriteOnce']
    assert by_kind(docs,'StorageClass')['rag-rwx']['provisioner']=='nfs.csi.k8s.io'
    assert not by_kind(docs,'Ingress')
    # Reuse all established container/secret invariants for the new application profile.
    appdocs=[d for d in docs if d['metadata'].get('namespace')!='rag-storage']
    import test.infrastructure.k8s.test_manifests as contracts
    monkeypatch.setattr(contracts,'render',lambda _:tuple(appdocs))
    restricted_contract(profile)
    secret_contract(profile)
    for d,pod in workloads(docs):
        assert all(c['resources'][bound][field] for c in pod['containers']+pod.get('initContainers',[])
                   for bound in ['requests','limits'] for field in ['cpu','memory'])
        assert all(':latest' not in c['image'] for c in pod['containers']+pod.get('initContainers',[]))
        if d['metadata'].get('namespace')=='rag-storage':
            assert d['metadata']['name']=='nfs-server'
            assert pod['containers'][0]['securityContext']['privileged'] is True
    if profile=='server-shadow':
        assert 'rag-assistant' not in {d['metadata'].get('namespace') for d in docs}
        quota=next(d for d in docs if d['kind']=='ResourceQuota' and d['metadata']['namespace']=='rag-shadow')
        assert quota['spec']['hard']['limits.memory']=='6Gi'
        for d in by_kind(docs,'ServiceMonitor').values():
            assert d['spec'].get('namespaceSelector',{}).get('matchNames',[namespace])==[namespace]
        for binding in by_kind(docs,'RoleBinding').values():
            assert all(subject.get('namespace',namespace)==namespace for subject in binding['subjects'])


@pytest.mark.parametrize('profile',PROFILES)
def test_fakes_networks_and_local_replica_budget(profile):
    docs=render(profile)
    deployments=by_kind(docs,'Deployment');policies=by_kind(docs,'NetworkPolicy')
    configs=by_kind(docs,'ConfigMap')
    for name in ['fake-frappe','fake-modal']:
        c=deployments[name]['spec']['template']['spec']['containers'][0]
        assert c['image']=='rag-assistant-app:2026.11.25-45893d4f2147'
        assert c['command'][:3]==['uvicorn','fake_runner:create_app','--factory']
        assert {'name':'FAKE_MODULE','value':name.replace('-','_')} in c['env']
    for name,fake in [('allow-private-frappe','fake-frappe'),('allow-modal-via-egress-proxy','fake-modal')]:
        edge=policies[name]['spec']['egress'][0]
        assert edge['to']==[{'podSelector':{'matchLabels':{NAME:fake}}}]
        assert edge['ports']==[{'protocol':'TCP','port':8080}]
    for d in policies.values():
        assert '192.0.2.' not in json.dumps(d)
        if profile=='server-shadow':
            assert '"rag.bdc/plane": "application"' not in json.dumps(d)
    for name in APP_SERVICES:
        pod=deployments[name]['spec']['template']['spec']
        assert not pod.get('hostAliases')
        data=configs[name+'-config']['data']
        assert data['RAVEN_SERVICE_AUTH_ENVIRONMENT']=='isolated'
        assert data['RAG_OTEL_EXPORT']=='otlp'
        assert data['OTEL_EXPORTER_OTLP_ENDPOINT']=='http://otel-collector.monitoring.svc:4317'
    assert configs['gateway-config']['data']['GATEWAY_ENVIRONMENT']=='isolated'
    assert configs['gateway-config']['data']['GATEWAY_SERVICE_AUTH_SITE']=='fake-frappe'
    assert not configs['gateway-config']['data']['HTTPS_PROXY']
    modal=deployments['fake-modal']['spec']['template']['spec']['containers'][0]
    assert '--ssl-certfile' in modal['command']
    gateway=deployments['gateway']
    assert gateway['spec']['replicas']==int(configs['gateway-scale']['data']['replicas'])==1
    assert by_kind(docs,'GatewayCapacity')['gateway']['spec']['replicas']==1
    assert by_kind(docs,'HorizontalPodAutoscaler')['gateway']['spec']['maxReplicas']==2
    assert by_kind(docs,'ScaledObject')['dispatcher']['spec']['maxReplicaCount']==2
    assert configs['gateway-config']['data']['GATEWAY_REPLICAS']=='1'
    # Application maximum regular-container memory <= 6 GiB, excluding cluster chart/system overhead.
    def mib(value):
        return float(value[:-2])*(1024 if value.endswith('Gi') else 1)
    memory=sum(mib(c['resources']['limits']['memory'])*d['spec'].get('replicas',1)
               for d in deployments.values() for c in d['spec']['template']['spec']['containers'])
    assert memory<=6144
    for name in ['rag-library-originals','rag-mobile-images','rag-lms-sync-reports','rag-public-tokenizer']:
        assert by_kind(docs,'PersistentVolumeClaim')[name]['spec']['resources']['requests']['storage']=='256Mi'


@pytest.mark.parametrize('profile',PROFILES)
def test_each_application_service_has_one_real_monitor(profile):
    docs=render(profile)
    monitors=by_kind(docs,'ServiceMonitor')
    services=by_kind(docs,'Service')
    required=set(APP_SERVICES)|set(DATA_SERVICES)|{'fake-frappe','fake-modal','gateway-capacity','queue-metrics','certificate-metrics'}
    for name in required:
        selected=[m for m in monitors.values() if m['spec']['selector'].get('matchLabels',{}).get(NAME)==name]
        assert len(selected)==1,name
        ports={p['name']:p for p in services[name]['spec']['ports']}
        assert selected[0]['spec']['endpoints'][0]['port'] in ports
        if name in {'api','dispatcher','raven-inbox','library-worker','queue-metrics','gateway-capacity','certificate-metrics','fake-frappe','fake-modal'}:
            assert ports['metrics']['port']==9108
    for cm in by_kind(docs,'ConfigMap').values():
        if cm['metadata'].get('labels',{}).get('grafana_dashboard')=='1':
            for payload in cm['data'].values():
                dashboard=json.loads(payload)
                assert dashboard['panels'] and dashboard['uid'].startswith('rag-')
                assert not any(label in payload for label in ['student_id=','request_id=','job_id='])
    dashboards=[d for d in docs if d['metadata'].get('labels',{}).get('grafana_dashboard')=='1']
    assert len(dashboards)==8
    for rule in by_kind(docs,'PrometheusRule').values():
        assert all(str(r.get('expr','')).strip() for group in rule['spec']['groups'] for r in group['rules'])
    platform=by_kind(docs,'PrometheusRule')['rag-platform-slos']['spec']['groups'][0]['rules']
    assert len([r for r in platform if 'Burn' in r.get('alert','') and ' and ' in r['expr']])==4
    assert any('rag_certificate_not_after_timestamp_seconds' in r['expr'] for r in platform)


def test_chart_versions_tail_sampling_and_log_label_privacy():
    docs=render('local-k3s');charts=by_kind(docs,'HelmChart')
    assert set(charts)=={'rag-monitoring','loki','tempo','alloy','otel-collector','keda','csi-driver-nfs'}
    lock=(K8S/'observability/versions.lock.md').read_text()
    for chart in charts.values():
        assert chart['spec']['version'] in lock
        assert chart['spec']['version'] not in {'latest','main','master'}
        assert chart['metadata']['namespace']=='kube-system'
        assert isinstance(yaml.safe_load(chart['spec']['valuesContent']),dict)
    otel=yaml.safe_load(charts['otel-collector']['spec']['valuesContent'])
    policies=otel['config']['processors']['tail_sampling']['policies']
    assert policies[0]['status_code']['status_codes']==['ERROR']
    assert policies[1]['type']=='latency'
    synthetic=policies[2]['and']['and_sub_policy']
    assert synthetic[0]['string_attribute']['key']=='load.synthetic'
    assert synthetic[1]['probabilistic']['sampling_percentage']==10
    assert otel['config']['service']['pipelines']['traces']['processors']==['memory_limiter','tail_sampling','batch']
    alloy=yaml.safe_load(charts['alloy']['spec']['valuesContent'])
    river=alloy['alloy']['configMap']['content']
    labelblock=river.split('stage.labels',1)[1].split('stage.structured_metadata',1)[0]
    assert not any(key in labelblock for key in ['request_id','job_id','trace_id'])
    assert all(key in river.split('stage.structured_metadata',1)[1] for key in ['request_id','job_id','trace_id'])
    prometheus=yaml.safe_load(charts['rag-monitoring']['spec']['valuesContent'])['prometheus']['prometheusSpec']
    assert prometheus['enableRemoteWriteReceiver'] is True
    assert prometheus['serviceMonitorSelectorNilUsesHelmValues'] is False


def test_backup_cronjobs_and_validation_discovery():
    for profile in PROFILES:
        docs=render(profile)
        for mode in ['mariadb','qdrant']:
            cron=by_kind(docs,'CronJob')['rag-backup-'+mode]
            assert cron['spec']['concurrencyPolicy']=='Forbid'
            assert cron['spec']['jobTemplate']['spec']['activeDeadlineSeconds']==1800
            assert cron['spec']['jobTemplate']['spec']['template']['spec']['containers'][0]['command'][-1]==mode
    script=(K8S/'tools/validate.sh').read_text()
    assert 'overlays/*/kustomization.yaml' in script and '--enable-helm' in script
    assert 'test/tools/cluster' in script
