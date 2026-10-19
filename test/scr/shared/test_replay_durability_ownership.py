"""Restart preflight cannot target an arbitrary or shared Redis container."""
import importlib.util
import json
from pathlib import Path
from types import SimpleNamespace
import pytest

spec=importlib.util.spec_from_file_location('replay_durability_helper',Path(__file__).with_name('test_service_auth_redis_integration.py'))
helper=importlib.util.module_from_spec(spec)
spec.loader.exec_module(helper)


def setup(monkeypatch):
    owner='a'*48
    name='rag-replay-test-test'
    labels={'rag.test.role':'service-auth-replay-durability','rag.test.owner':owner}
    container={'Id':'f'*64,'Config':{'Labels':dict(labels)},'NetworkSettings':{'Ports':{'6379/tcp':[{'HostIp':'127.0.0.1','HostPort':'34567'}]},'Networks':{name:{}}}}
    network={'Labels':dict(labels)}
    calls=[]
    def run(args,**kwargs):
        calls.append(args)
        assert args[:3] in (['docker','container','inspect'],['docker','network','inspect'])
        return SimpleNamespace(stdout=json.dumps([container if args[1]=='container' else network]))
    monkeypatch.setattr(helper.subprocess,'run',run)
    monkeypatch.setenv('RAVEN_TEST_REPLAY_CONTAINER',name)
    monkeypatch.setenv('RAVEN_TEST_REPLAY_OWNER_TOKEN',owner)
    return container,network,calls


def test_owned_disposable_target_resolves_immutable_id(monkeypatch):
    container,_,_=setup(monkeypatch)
    assert helper._owned_replay_container('redis://127.0.0.1:34567/0')==container['Id']


@pytest.mark.parametrize('kind',['owner','network','port','public-bind','shared-name'])
def test_unsafe_restart_target_rejected(monkeypatch,kind):
    container,network,calls=setup(monkeypatch)
    if kind=='owner':container['Config']['Labels']['rag.test.owner']='wrong'
    if kind=='network':network['Labels']['rag.test.owner']='wrong'
    if kind=='port':container['NetworkSettings']['Ports']['6379/tcp'][0]['HostPort']='6379'
    if kind=='public-bind':container['NetworkSettings']['Ports']['6379/tcp'][0]['HostIp']='0.0.0.0'
    if kind=='shared-name':monkeypatch.setenv('RAVEN_TEST_REPLAY_CONTAINER','raven_isolated-raven-service-auth-replay-1')
    with pytest.raises(AssertionError):helper._owned_replay_container('redis://127.0.0.1:34567/0')
    assert not any('restart' in call for call in calls)
