"""Offline safety tests; no nft, Docker, secrets, sockets or subprocess execution."""
import copy
import importlib.util
import json
from pathlib import Path
import subprocess
import sys

import pytest

ROOT = Path(__file__).resolve().parents[3]


def load(name):
    spec = importlib.util.spec_from_file_location(name, ROOT / "tools/production" / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


guard = load("owned_port_guard")
stack = load("owned_stack")
replay = load("render_owned_replay")


def table():
    return {"nftables": [
        {"metainfo": {"json_schema_version": 1}},
        {"table": {"family": "inet", "name": "rag_port_guard", "comment": "rag-owned-port-guard-v1"}},
        {"chain": {"family": "inet", "table": "rag_port_guard", "name": "ingress", "type": "filter", "hook": "prerouting", "prio": -310, "policy": "accept"}},
        *[{"rule": {"family": "inet", "table": "rag_port_guard", "chain": "ingress", "expr": expr}} for expr in guard.expected_rules()]]}


def config(project="rag-assistant"):
    services = stack.STACK_SERVICES if project == "rag-assistant" else {"replay"}
    result = {"name": project, "services": {name: {"restart": "no"} for name in services}}
    networks = stack.NETWORKS if project == "rag-assistant" else {"rag-bridge-replay-network"}
    volumes = stack.VOLUMES if project == "rag-assistant" else {"rag-bridge-replay-data"}
    result["networks"] = {name: {"name": name} for name in networks}
    result["volumes"] = {name: {"name": name} for name in volumes}
    name, port, target = ("api", "8443", 8443) if project == "rag-assistant" else ("replay", "16379", 6379)
    result["services"][name]["ports"] = [{"host_ip": "100.84.70.7", "target": target, "published": port, "protocol": "tcp"}]
    return result


def test_guard_valid_and_only_owned_atomic_transaction():
    guard.validate_table(table())
    text = guard.transaction(True)
    assert text.startswith("delete table inet rag_port_guard\ntable inet rag_port_guard")
    assert "flush ruleset" not in text and "DOCKER-USER" not in text
    assert "output" not in text and "priority -310" in text


@pytest.mark.parametrize("change", ["priority", "hook", "interface", "source", "destination", "port", "verdict", "extra_rule", "extra_chain", "table", "comment", "accept_first", "drop_removed", "string_ports", "dormant"])
def test_guard_rejects_semantic_drift(change):
    doc = table()
    chain = doc["nftables"][2]["chain"]
    rules = doc["nftables"][3:]
    if change == "dormant": doc["nftables"][1]["table"]["flags"] = ["dormant"]
    elif change == "priority": chain["prio"] = 0
    elif change == "hook": chain["hook"] = "forward"
    elif change == "interface": rules[0]["rule"]["expr"][4]["match"]["right"] = "eth0"
    elif change == "source": rules[0]["rule"]["expr"][5]["match"]["right"] = "0.0.0.0/0"
    elif change == "destination": rules[0]["rule"]["expr"][1]["match"]["right"] = "100.84.70.8"
    elif change == "port": rules[0]["rule"]["expr"][3]["match"]["right"]["set"] = [8443]
    elif change == "verdict": rules[1]["rule"]["expr"][-1] = {"accept": None}
    elif change == "extra_rule": doc["nftables"].append(copy.deepcopy(rules[0]))
    elif change == "extra_chain": doc["nftables"].append({"chain": copy.deepcopy(chain)})
    elif change == "table": doc["nftables"][1]["table"]["name"] = "other"
    elif change == "comment": doc["nftables"][1]["table"]["comment"] = "foreign"
    elif change == "accept_first": rules[0]["rule"]["expr"] = [{"accept": None}]
    elif change == "drop_removed": doc["nftables"].pop()
    elif change == "string_ports": rules[0]["rule"]["expr"][3]["match"]["right"]["set"] = ["8443", "16379"]
    with pytest.raises(ValueError): guard.validate_table(doc)


def test_failed_atomic_precheck_does_not_apply(monkeypatch, tmp_path):
    calls = []
    monkeypatch.setattr(guard.os, "geteuid", lambda: 0)
    monkeypatch.setattr(guard, "open", lambda *a, **kw: (tmp_path / "lock").open("a"), raising=False)
    def run(argv, **kw):
        calls.append(argv)
        if "list" in argv: return subprocess.CompletedProcess(argv, 0, json.dumps(table()), "")
        return subprocess.CompletedProcess(argv, 1, "", "")
    monkeypatch.setattr(guard, "run", run)
    monkeypatch.setattr(sys, "argv", ["guard", "apply"])
    with pytest.raises(ValueError): guard.main()
    assert not any(argv[:3] == ["nft", "-f", "-"] for argv in calls)


@pytest.mark.parametrize("change", ["restart", "extra_service", "wildcard", "ipv6", "extra_port", "other_port", "host_network", "routed", "network_ipv6", "build", "privileged"])
def test_compose_fails_closed(change):
    doc = config()
    api = doc["services"]["api"]
    if change == "restart": api["restart"] = "unless-stopped"
    elif change == "extra_service": doc["services"]["university"] = {"restart": "no"}
    elif change == "wildcard": api["ports"][0]["host_ip"] = "0.0.0.0"
    elif change == "ipv6": api["ports"][0]["host_ip"] = "::"
    elif change == "extra_port": api["ports"].append(copy.deepcopy(api["ports"][0]))
    elif change == "other_port": doc["services"]["redis"]["ports"] = api["ports"]
    elif change == "host_network": api["network_mode"] = "host"
    elif change == "routed": doc["networks"] = {"egress": {"driver_opts": {"com.docker.network.bridge.gateway_mode_ipv4": "routed"}}}
    elif change == "network_ipv6": doc["networks"] = {"egress": {"enable_ipv6": True}}
    elif change == "build": api["build"] = "."
    elif change == "privileged": api["privileged"] = True
    with pytest.raises(ValueError): stack.validate_compose(doc, "rag-assistant")


def test_explicit_order_preserves_trace_override(tmp_path,monkeypatch):
    monkeypatch.setattr(stack,"verify_inputs",lambda project:None)
    inputs = []
    for name in ["compose.yml", "production.override.yml", "trace.override.yml", "restart-no.override.yml"]:
        p = tmp_path / name
        p.write_text("services: {}\n")
        inputs.append(str(p))
    project = {"name": "rag-assistant", "compose_files": inputs, "env_files": [], "services": sorted(stack.RUNNING_STACK)}
    argv = stack.compose_prefix(project)
    assert [argv[i + 1] for i, value in enumerate(argv) if value == "-f"] == inputs


def test_guard_failure_prevents_any_compose(monkeypatch):
    monkeypatch.setattr(stack,"verify_inputs",lambda project:None)
    monkeypatch.setattr(stack.os, "geteuid", lambda: 0)
    monkeypatch.setattr(stack, "load_plan", lambda path: {"projects": []})
    monkeypatch.setattr(stack, "host_preflight", lambda: None)
    calls = []
    def command(argv):
        calls.append(argv)
        return subprocess.CompletedProcess(argv, 1, "SECRET_ENV_REDIS_URL", "SECRET")
    monkeypatch.setattr(stack, "command", command)
    monkeypatch.setattr(sys, "argv", ["stack", "up", "--plan", "/plan.json"])
    with pytest.raises(ValueError) as exc: stack.main()
    assert "SECRET" not in str(exc.value)
    assert len(calls) == 1 and "owned_port_guard.py" in calls[0][1]


def test_replay_tls_acl_storage_resources():
    image = "localhost/replay@sha256:" + "a" * 64
    result = replay.files(image, 999, 999, "sha256:" + "a" * 64)
    doc = json.loads(result["compose.json"])
    stack.validate_compose(doc, "rag-bridge-replay")
    service = doc["services"]["replay"]
    assert service["user"] == "999:999" and service["restart"] == "no"
    assert service["mem_limit"] == "256m" and service["cpus"] == 0.5
    assert doc["volumes"] == {"rag-bridge-replay-data": {"name": "rag-bridge-replay-data"}}
    assert doc["networks"]["replay"]["ipam"]["config"] == [{"subnet": "172.30.252.0/24"}]
    text = result["redis.conf"]
    for required in ["port 0\n", "tls-port 6379", "appendonly yes", "appendfsync always", "maxmemory-policy noeviction", "tls-auth-clients no"]:
        assert required in text
    assert "password" not in text and "redis://" not in text


@pytest.mark.parametrize("image,uid,gid", [("redis:latest bad", 999, 999), ("r@sha256:" + "a" * 64, 0, 999), ("r@sha256:" + "a" * 64 + "\n", 999, 999)])
def test_replay_rejects_unapproved_inputs(image, uid, gid):
    with pytest.raises(ValueError): replay.files(image, uid, gid, "sha256:" + "a" * 64)


def test_unit_has_no_shared_docker_dependency_or_guard_cleanup():
    directory = ROOT / "infrastructure/production/owned-lifecycle"
    own = (directory / "rag-stack.service").read_text()
    firewall = (directory / "rag-port-guard.service").read_text()
    assert "Requires=rag-port-guard.service" in own
    assert "Requires=docker.service" not in own
    assert "ExecStop=" not in firewall
    assert "PartOf=docker.service" not in firewall
    assert "preflight" in own and "--plan" in own


def test_runtime_inspect_only_whitelisted_fields():
    assert "--format" in inspect_runtime_commands()
    assert ".Config.Env" not in stack.INSPECT
    assert ".Config.Healthcheck" not in stack.INSPECT
    assert ".State.Health.Status" in stack.INSPECT


def inspect_runtime_commands():
    import inspect
    return inspect.getsource(stack.assert_runtime)


def test_actual_stopped_check_and_restart_no(monkeypatch):
    monkeypatch.setattr(stack,"verify_inputs",lambda project:None)
    project = {"name":"rag-bridge-replay","compose_files":["/opt/rag-bridge-replay/compose.json"],"env_files":[],"services":["replay"],"expected_image_ids":{"replay":"sha256:"+"a"*64},"expected_container_ids":{"replay":"id"},"binds":{"replay":[]}}
    values = ["id", "sha256:"+"a"*64, True, 0, "healthy", "rag-bridge-replay", "replay", "no", {"6379/tcp":[{"HostIp":"100.84.70.7","HostPort":"16379"}]}, "rag-bridge-replay-network", False, {"rag-bridge-replay-network":{}}, []]
    def command(argv, **kw):
        out = "id\n" if "ps" in argv else json.dumps(values)
        return subprocess.CompletedProcess(argv,0,out,"")
    monkeypatch.setattr(stack,"command",command)
    with pytest.raises(ValueError): stack.assert_runtime(project,healthy=False,stopped=True)
    values[2]=False
    stack.assert_runtime(project,healthy=False,stopped=True)
    values[7]="unless-stopped"
    with pytest.raises(ValueError): stack.assert_runtime(project,healthy=False)


def test_image_id_mismatch_refused(monkeypatch):
    monkeypatch.setattr(stack,"verify_inputs",lambda project:None)
    project = {"name":"rag-bridge-replay","compose_files":[],"env_files":[],"services":["replay"],"expected_image_ids":{"replay":"sha256:"+"a"*64},"expected_container_ids":{"replay":"id"},"binds":{"replay":[]}}
    values=["id","sha256:"+"b"*64,True,0,"healthy","rag-bridge-replay","replay","no",{},"rag-bridge-replay-network",False,{},[]]
    monkeypatch.setattr(stack,"command",lambda argv,**kw: subprocess.CompletedProcess(argv,0,"id\n" if "ps" in argv else json.dumps(values),""))
    with pytest.raises(ValueError): stack.assert_runtime(project)


def test_library_gate_offline_and_owned_names(monkeypatch):
    calls=[]
    monkeypatch.setattr(stack,"command",lambda argv,**kw: (calls.append((argv,kw)) or subprocess.CompletedProcess(argv,0,"","")))
    stack.library_gate("sha256:"+"a"*64)
    runs=[argv for argv,kw in calls if "run" in argv]
    assert len(runs)==2
    for argv in runs:
        assert argv[argv.index("--network")+1]=="none" and "--read-only" in argv
        assert argv[argv.index("--pull")+1]=="never"
        assert argv[argv.index("--name")+1].startswith("rag-owned-gate-")
    assert all(kw.get("timeout",20)<=30 for argv,kw in calls)


def test_replay_health_resp_fail_closed():
    import io
    health=load("owned_replay_health")
    assert health.read_reply(io.BytesIO(b"*2\r\n$10\r\nappendonly\r\n$3\r\nyes\r\n"))==["appendonly","yes"]
    for raw in [b"-DENIED\r\n",b"$1000000\r\n",b"$3\r\ny",b"*99\r\n"]:
        with pytest.raises(ValueError): health.read_reply(io.BytesIO(raw))


def test_replay_shell_never_password_argv():
    rendered=replay.files("localhost/replay:verified",999,999,"sha256:"+"a"*64)
    shell=rendered["health.sh"]
    assert "IFS= read -r REDISCLI_AUTH <" in shell
    assert "export REDISCLI_AUTH" in shell
    assert "--insecure" not in shell and "-a " not in shell and "cat " not in shell
    assert "--tls" in shell and "--cacert" in shell


def test_stop_writers_first_replay_last_and_verify_each_group(monkeypatch):
    names=[*sorted(stack.RUNNING_STACK),'replay']
    projects=[{'name':'rag-assistant','expected_container_ids':{n:'id-'+n for n in stack.RUNNING_STACK},'expected_image_ids':{n:'image' for n in stack.RUNNING_STACK}}, {'name':'rag-bridge-replay','expected_container_ids':{'replay':'id-replay'},'expected_image_ids':{'replay':'image'}}]
    calls=[];stopped=set()
    def command(argv,**kw):
        calls.append(argv)
        cid=argv[-1];service=cid.removeprefix('id-');owner='rag-bridge-replay' if service=='replay' else 'rag-assistant'
        if argv[1]=='stop': stopped.add(cid); return subprocess.CompletedProcess(argv,0,'','')
        row=[cid,'image',cid not in stopped,0,None,owner,service,'no',{},'none',False,{},[]]
        return subprocess.CompletedProcess(argv,0,json.dumps(row),'')
    monkeypatch.setattr(stack,'command',command)
    stack.stop_owned({'projects':projects})
    stopcalls=[c for c in calls if c[1]=='stop']
    assert [c[-1] for c in stopcalls[:4]]==['id-api','id-dispatcher','id-raven-inbox','id-library-worker']
    assert stopcalls[-1][-1]=='id-replay'
    assert len(stopped)==10


def test_stop_failure_does_not_abandon_remaining_owned_ids(monkeypatch):
    project={'name':'rag-assistant','expected_container_ids':{n:'id-'+n for n in stack.RUNNING_STACK},'expected_image_ids':{n:'image' for n in stack.RUNNING_STACK}}
    calls=[];stopped=set()
    def command(argv,**kw):
        cid=argv[-1];service=cid.removeprefix('id-');calls.append(argv)
        if argv[1]=='stop':
            if service=='api': return subprocess.CompletedProcess(argv,1,'SECRET','')
            stopped.add(cid);return subprocess.CompletedProcess(argv,0,'','')
        return subprocess.CompletedProcess(argv,0,json.dumps([cid,'image',cid not in stopped,0,None,'rag-assistant',service,'no',{},'none',False,{},[]]),'')
    monkeypatch.setattr(stack,'command',command)
    with pytest.raises(ValueError) as error: stack.stop_owned({'projects':[project]})
    assert len([c for c in calls if c[1]=='stop'])==9
    assert 'SECRET' not in str(error.value)


def test_ops_artifact_renders_versioned_unit_paths(tmp_path, monkeypatch):
    builder=load('build_owned_ops'); revision='a'*40
    repo=tmp_path/'repo';repo.mkdir();out=tmp_path/'out';out.mkdir()
    mapping={}
    for rel,target in [('tools/production/'+n,n) for n in builder.SCRIPTS]+[('infrastructure/production/owned-lifecycle/'+n,n) for n in builder.DOCS]:
        actual=ROOT/rel;data=actual.read_bytes();destination=repo/rel;destination.parent.mkdir(parents=True,exist_ok=True);destination.write_bytes(data);mapping[revision+':'+rel]=data
    monkeypatch.setattr(builder,'git',lambda repo,*args:b'' if args[0]=='cat-file' else mapping[args[1]])
    builder.build(repo,revision,out)
    for name in ['rag-stack.service','rag-port-guard.service']:
        text=(out/('owned-lifecycle-'+revision)/name).read_text()
        assert '/opt/rag-owned-lifecycle/'+revision+'/' in text
        assert '/opt/rag-owned-lifecycle/owned_stack.py' not in text
        assert '/opt/rag-owned-lifecycle/owned_port_guard.py' not in text


def test_real_owned_bind_policy_allows_approved_trace_and_tls(monkeypatch):
    monkeypatch.setattr(stack,"ragsvc_ids",lambda:(999,987))
    from types import SimpleNamespace
    def info(path):
        if str(path)=='/opt/rag-assistant/trace-receipts': return SimpleNamespace(st_uid=10001,st_gid=10001,st_mode=0o40700)
        if str(path)=='/opt/rag-bridge-replay/secrets/tls': return SimpleNamespace(st_uid=999,st_gid=999,st_mode=0o40500)
        return SimpleNamespace(st_uid=0,st_gid=0,st_mode=0o40700)
    monkeypatch.setattr(Path,'stat',info)
    monkeypatch.setattr(Path,'is_symlink',lambda p:False)
    actual=[{'Source':'/opt/rag-assistant/trace-receipts','Destination':'/var/lib/raven-trace-receipts','RW':True}]
    policy=[{'source':actual[0]['Source'],'target':actual[0]['Destination'],'uid':10001,'gid':10001,'mode':'0700','read_only':False}]
    stack.validate_binds(actual,policy)
    actual=[{'Source':'/opt/rag-bridge-replay/secrets/tls','Destination':'/run/replay/tls','RW':False}]
    policy=[{'source':actual[0]['Source'],'target':actual[0]['Destination'],'uid':999,'gid':999,'mode':'0500','read_only':True}]
    stack.validate_binds(actual,policy)
    actual[0]['RW']=True
    with pytest.raises(ValueError): stack.validate_binds(actual,policy)
    actual[0]['Source']='/opt/university/tls'
    with pytest.raises(ValueError): stack.validate_binds(actual,policy)


def test_runtime_refuses_replaced_approved_container(monkeypatch):
    monkeypatch.setattr(stack,"verify_inputs",lambda project:None)
    project={"name":"rag-bridge-replay","compose_files":[],"env_files":[],"expected_container_ids":{"replay":"approved"}}
    monkeypatch.setattr(stack,"command",lambda argv,**kw:subprocess.CompletedProcess(argv,0,"substituted\n",""))
    with pytest.raises(ValueError): stack.assert_runtime(project,healthy=False)


def test_plan_output_private_even_umask022(tmp_path, monkeypatch):
    import os
    renderer=load('render_owned_stack_plan');images=tmp_path/'images.json';images.write_text('{}');policy=tmp_path/'policy.json';policy.write_text(json.dumps({p:{'expected_container_ids':{},'binds':{}} for p in ['rag-assistant','rag-bridge-replay']}));out=tmp_path/'plan.json'
    argv=['render','--stack-compose','/opt/rag-assistant/base.yml','--stack-compose','/opt/rag-assistant/restart-no.override.yml','--stack-env-file','/opt/rag-assistant/config/.env.production','--stack-env-file','/opt/rag-assistant/releases/approved/infrastructure/production/release.env','--replay-compose','/opt/rag-bridge-replay/compose.json','--receipts','/opt/rag-assistant/receipts','--stack-image-ids',str(images),'--replay-image-id','sha256:'+'a'*64,'--approved-container-policy',str(policy),'--approved-input-sha256',str(policy),'--provisioning-receipt','/opt/rag-assistant/approval.json','--provisioning-receipt-sha256','a'*64,'--out',str(out)]
    monkeypatch.setattr(sys,'argv',argv);previous=os.umask(0o022)
    try: renderer.main()
    finally: os.umask(previous)
    assert out.stat().st_mode&0o777==0o600


def test_tar_metadata_root_owned_and_no_mac_identity(tmp_path,monkeypatch):
    import tarfile
    builder=load('build_owned_ops'); revision='b'*40;repo=tmp_path/'repo';repo.mkdir();out=tmp_path/'out';out.mkdir();mapping={}
    for rel,target in [('tools/production/'+n,n) for n in builder.SCRIPTS]+[('infrastructure/production/owned-lifecycle/'+n,n) for n in builder.DOCS]:
        data=(ROOT/rel).read_bytes();p=repo/rel;p.parent.mkdir(parents=True,exist_ok=True);p.write_bytes(data);mapping[revision+':'+rel]=data
    monkeypatch.setattr(builder,'git',lambda repo,*args:b'' if args[0]=='cat-file' else mapping[args[1]])
    builder.build(repo,revision,out)
    with tarfile.open(out/('owned-lifecycle-'+revision+'.tar')) as tar:
        assert all(i.uid==i.gid==0 and i.mode==0o644 and i.uname==i.gname=='root' and not i.pax_headers for i in tar.getmembers())


def test_resp_deep_nesting_rejected():
    import io
    health=load('owned_replay_health')
    with pytest.raises(ValueError): health.read_reply(io.BytesIO(b'*1\r\n'*10+b'+OK\r\n'))


@pytest.mark.parametrize('failure',['final_postcheck','receipt'])
def test_failed_up_final_checks_or_receipt_stop_owned_ids(monkeypatch, failure):
    monkeypatch.setattr(stack,'verify_inputs',lambda project:None)
    projects=[{'name':'rag-assistant','compose_files':[],'env_files':[],'expected_image_ids':{'api':'sha256:'+'a'*64}}, {'name':'rag-bridge-replay','compose_files':[],'env_files':[],'expected_image_ids':{'replay':'sha256:'+'a'*64}}]
    plan={'projects':projects};starts=[];stops=[];checks=[]
    monkeypatch.setattr(stack.os,'geteuid',lambda:0)
    monkeypatch.setattr(stack,'load_plan',lambda path:plan)
    monkeypatch.setattr(stack,'host_preflight',lambda:None)
    monkeypatch.setattr(stack,'validate_compose',lambda *a:None)
    monkeypatch.setattr(stack,'start_preprovisioned',lambda *a:starts.append('started'))
    monkeypatch.setattr(stack,'stop_owned',lambda p:stops.append(p))
    def runtime(project,**kw):
        checks.append(project['name'])
        if failure=='final_postcheck' and len(checks)==3: raise ValueError('late postcheck failed')
        return []
    monkeypatch.setattr(stack,'assert_runtime',runtime)
    def save(*args):
        if failure=='receipt': raise OSError('receipt unavailable')
    monkeypatch.setattr(stack,'save_receipt',save)
    def command(argv,**kw):
        if 'config' in argv:
            name=argv[argv.index('--project-name')+1];service='api' if name=='rag-assistant' else 'replay'
            out=json.dumps({'services':{service:{'image':'approved'}}})
        elif 'image' in argv: out=json.dumps('sha256:'+'a'*64)
        else: out=''
        return subprocess.CompletedProcess(argv,0,out,'')
    monkeypatch.setattr(stack,'command',command)
    monkeypatch.setattr(sys,'argv',['stack','up','--plan','/plan'])
    with pytest.raises((ValueError,OSError)): stack.main()
    assert starts==['started'] and stops==[plan]


def test_failed_systemd_start_contract_uses_execstoppost_only():
    text=(ROOT/'infrastructure/production/owned-lifecycle/rag-stack.service').read_text()
    values=dict(line.split('=',1) for line in text.splitlines() if '=' in line)
    assert 'ExecStop' not in values
    assert values['ExecStopPost'].endswith(' stop --plan /opt/rag-owned-lifecycle/owned-stack-plan.json')
    assert values['Requires']=='rag-port-guard.service'
    assert int(values['TimeoutStartSec'])>=3600 and int(values['TimeoutStopSec'])>=900


def test_every_compose_command_preserves_both_env_files_order_without_reading(monkeypatch,tmp_path):
    monkeypatch.setattr(stack,"verify_inputs",lambda project:None)
    first=tmp_path/'.env.production';second=tmp_path/'release.env'
    first.write_bytes(b'OFFLINE_MARKER=first\n');second.write_bytes(b'OFFLINE_MARKER=second\n')
    before={p:p.read_bytes() for p in (first,second)}
    project={'name':'rag-assistant','env_files':[str(first),str(second)],'compose_files':['/opt/rag-assistant/base.yml','/opt/rag-assistant/trace.override.yml','/opt/rag-assistant/restart-no.override.yml']}
    original=Path.read_text
    def guarded_read(path,*args,**kwargs):
        if path in before: raise AssertionError('env contents must not be read by lifecycle')
        return original(path,*args,**kwargs)
    monkeypatch.setattr(Path,'read_text',guarded_read)
    for suffix in [['config','--format','json'],['ps','--all','--quiet']]:
        argv=stack.compose_prefix(project)+suffix
        envs=[argv[i+1] for i,arg in enumerate(argv) if arg=='--env-file']
        assert envs==[str(first),str(second)]
        assert argv.index(str(second))<argv.index('-f')
    assert {p:p.read_bytes() for p in before}==before


def test_generator_keeps_env_order_without_touching_contents(tmp_path,monkeypatch):
    renderer=load('render_owned_stack_plan');first=tmp_path/'.env.production';second=tmp_path/'release.env';first.write_bytes(b'DUMMY_ONLY=production\n');second.write_bytes(b'DUMMY_ONLY=release\n');original={p:p.read_bytes() for p in (first,second)}
    images=tmp_path/'ids.json';images.write_text('{}');policy=tmp_path/'policy.json';policy.write_text(json.dumps({p:{'expected_container_ids':{},'binds':{}} for p in ['rag-assistant','rag-bridge-replay']}));output=tmp_path/'plan.json'
    argv=['render','--stack-compose','/opt/rag-assistant/base.yml','--stack-compose','/opt/rag-assistant/restart-no.override.yml','--stack-env-file',str(first),'--stack-env-file',str(second),'--replay-compose','/opt/rag-bridge-replay/compose.json','--receipts','/opt/rag-assistant/receipts','--stack-image-ids',str(images),'--replay-image-id','sha256:'+'a'*64,'--approved-container-policy',str(policy),'--approved-input-sha256',str(policy),'--provisioning-receipt','/opt/rag-assistant/approval.json','--provisioning-receipt-sha256','a'*64,'--out',str(output)]
    monkeypatch.setattr(sys,'argv',argv);renderer.main()
    result=json.loads(output.read_text())
    assert result['projects'][0]['env_files']==[str(first),str(second)]
    assert result['projects'][1]['env_files']==[]
    assert {p:p.read_bytes() for p in original}==original
    assert 'DUMMY_ONLY' not in output.read_text()


@pytest.mark.parametrize('envs',[['/opt/rag-assistant/release.env','/opt/rag-assistant/.env.production'],['/opt/rag-assistant/.env.production']])
def test_generator_refuses_dropped_or_reversed_release_env(tmp_path,monkeypatch,envs):
    renderer=load('render_owned_stack_plan');argv=['render','--stack-compose','/opt/rag-assistant/base.yml','--stack-compose','/opt/rag-assistant/restart-no.override.yml']
    for env in envs: argv+=['--stack-env-file',env]
    argv+=['--replay-compose','/opt/rag-bridge-replay/compose.json','--receipts','/opt/rag-assistant/receipts','--stack-image-ids',str(tmp_path/'unused'),'--replay-image-id','sha256:'+'a'*64,'--approved-container-policy',str(tmp_path/'unused'),'--approved-input-sha256',str(tmp_path/'unused'),'--provisioning-receipt','/opt/rag-assistant/approval.json','--provisioning-receipt-sha256','a'*64,'--out',str(tmp_path/'plan')]
    monkeypatch.setattr(sys,'argv',argv)
    with pytest.raises(SystemExit): renderer.main()
    assert not (tmp_path/'plan').exists()


def test_dedicated_account_only_not_arbitrary_trusted_uid(monkeypatch):
    from types import SimpleNamespace
    monkeypatch.setattr(stack.pwd,'getpwnam',lambda name:SimpleNamespace(pw_uid=999,pw_gid=987,pw_dir='/opt/rag-assistant'))
    assert stack.ragsvc_ids()==(999,987)
    monkeypatch.setattr(stack.pwd,'getpwnam',lambda name:SimpleNamespace(pw_uid=0,pw_gid=0,pw_dir='/opt/rag-assistant'))
    with pytest.raises(ValueError): stack.ragsvc_ids()


def test_existing_ragsvc_inputs_and_root_only_ops_separation(monkeypatch):
    from types import SimpleNamespace
    monkeypatch.setattr(stack,'ragsvc_ids',lambda:(999,987))
    monkeypatch.setattr(Path,'is_symlink',lambda p:False)
    def info(path):
        if str(path).startswith('/opt/rag-assistant'): return SimpleNamespace(st_uid=999,st_gid=987,st_mode=0o40550)
        return SimpleNamespace(st_uid=0,st_gid=0,st_mode=0o40755)
    monkeypatch.setattr(Path,'stat',info)
    stack.check_ancestors(Path('/opt/rag-assistant/releases/reviewed/infrastructure/production/compose.yml'),project=True)
    with pytest.raises(ValueError): stack.owned_path('/opt/rag-assistant/ops/helper.py')
    monkeypatch.setattr(Path,'stat',lambda p:SimpleNamespace(st_uid=999,st_gid=987,st_mode=0o40750))
    with pytest.raises(ValueError): stack.check_ancestors(Path('/opt/rag-owned-lifecycle/helper.py'))


def test_root_plan_hash_binding_rechecked_each_compose_command(tmp_path,monkeypatch):
    first=tmp_path/'.env.production';second=tmp_path/'release.env';compose=tmp_path/'compose.yml'
    for path,text in [(first,b'OFFLINE_FIRST=1\n'),(second,b'OFFLINE_SECOND=2\n'),(compose,b'services: {}\n')]: path.write_bytes(text)
    first.chmod(0o600)
    import hashlib
    paths=[str(compose),str(first),str(second)]
    project={'name':'rag-assistant','compose_files':[str(compose)],'env_files':[str(first),str(second)],'input_sha256':{name:hashlib.sha256(Path(name).read_bytes()).hexdigest() for name in paths}}
    monkeypatch.setattr(stack,'project_input',lambda name:Path(name))
    stack.compose_prefix(project)
    second.write_bytes(b'OFFLINE_SECOND=changed\n')
    with pytest.raises(ValueError): stack.compose_prefix(project)
    assert first.read_bytes()==b'OFFLINE_FIRST=1\n'


def test_untrusted_project_ancestor_and_symlink_rejected(monkeypatch):
    from types import SimpleNamespace
    monkeypatch.setattr(stack,'ragsvc_ids',lambda:(999,987))
    monkeypatch.setattr(Path,'stat',lambda p:SimpleNamespace(st_uid=1234,st_gid=1234,st_mode=0o40700))
    monkeypatch.setattr(Path,'is_symlink',lambda p:False)
    with pytest.raises(ValueError): stack.check_ancestors(Path('/opt/rag-assistant/file'),project=True)
    monkeypatch.setattr(Path,'is_symlink',lambda p:True)
    with pytest.raises(ValueError): stack.check_ancestors(Path('/opt/rag-owned-lifecycle/file'))


@pytest.fixture
def final_input_layout(monkeypatch):
    from types import SimpleNamespace
    import hashlib
    production='/opt/rag-assistant/config/.env.production'
    release='/opt/rag-assistant/releases/'+'4d'*20+'/infrastructure/production/'
    ops='/opt/rag-owned-lifecycle/'+'c'*40+'/restart-no.override.yml'
    files={production:[999,987,0o600],release+'release.env':[999,987,0o440],release+'compose.yml':[999,987,0o440],'/opt/rag-assistant/config/lifecycle.override.yml':[0,0,0o600],ops:[0,0,0o644]}
    monkeypatch.setattr(stack,'ragsvc_ids',lambda:(999,987))
    monkeypatch.setattr(Path,'is_symlink',lambda p:False)
    def info(path):
        if str(path) in files:
            uid,gid,mode=files[str(path)];return SimpleNamespace(st_uid=uid,st_gid=gid,st_mode=0o100000|mode)
        uid,gid=(999,987) if str(path).startswith('/opt/rag-assistant') else (0,0)
        return SimpleNamespace(st_uid=uid,st_gid=gid,st_mode=0o40750)
    monkeypatch.setattr(Path,'stat',info)
    monkeypatch.setattr(Path,'read_bytes',lambda p:b'SYNTHETIC_INPUT_ONLY')
    project={'name':'rag-assistant','compose_files':[release+'compose.yml','/opt/rag-assistant/config/lifecycle.override.yml',ops],'env_files':[production,release+'release.env']}
    project['input_sha256']={name:hashlib.sha256(b'SYNTHETIC_INPUT_ONLY').hexdigest() for name in project['compose_files']+project['env_files']}
    return project,files,production,ops


def test_final_ragsvc_release_and_root_ops_override_layout(final_input_layout):
    project,files,production,ops=final_input_layout
    stack.verify_inputs(project)
    argv=stack.compose_prefix(project)
    assert [argv[i+1] for i,v in enumerate(argv) if v=='-f'][-1]==ops
    files[ops][0]=999
    with pytest.raises(ValueError): stack.verify_inputs(project)


def test_first_env_private_but_nonsecret_release_440_accepted(final_input_layout):
    project,files,production,ops=final_input_layout
    stack.verify_inputs(project)
    files[production][2]=0o640
    with pytest.raises(ValueError): stack.verify_inputs(project)


def test_owned_inventory_and_runtime_order_include_raven_and_mobile_volume():
    renderer = load('render_owned_stack_plan')
    assert 'raven-inbox' in stack.STACK_SERVICES
    assert 'raven-inbox' in stack.RUNNING_STACK
    assert 'raven-inbox' in renderer.SERVICES
    assert 'rag-assistant-mobile-images' in stack.VOLUMES


def test_restart_override_disables_raven_inbox_restart():
    import yaml
    path = ROOT / 'infrastructure/production/owned-lifecycle/restart-no.override.yml'
    assert yaml.safe_load(path.read_text())['services']['raven-inbox']['restart'] == 'no'
