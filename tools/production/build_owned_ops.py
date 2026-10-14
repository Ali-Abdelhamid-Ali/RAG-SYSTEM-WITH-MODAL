#!/usr/bin/env python3
"""Build separate nonsecret owned ops artifact from exactly committed files."""
import argparse
import hashlib
import json
from pathlib import Path
import re
import subprocess
import tarfile

SCRIPTS = ['owned_port_guard.py','owned_stack.py','render_owned_replay.py','render_owned_stack_plan.py','provision_owned_replay_tls.py','owned_replay_health.py']
DOCS = ['restart-no.override.yml','rag-port-guard.service','rag-stack.service','G2_SUPPLEMENT.md','VM_TEST_RECIPE.md']


def git(repo, *args):
    result=subprocess.run(['git','-C',str(repo),*args],capture_output=True,check=False,timeout=20)
    if result.returncode: raise ValueError('committed ops source unavailable')
    return result.stdout


def build(repo: Path, revision: str, out: Path):
    if not re.fullmatch('[0-9a-f]{40}',revision): raise ValueError('exact revision required')
    git(repo,'cat-file','-e',revision+'^{commit}')
    directory=out/('owned-lifecycle-'+revision)
    directory.mkdir(mode=0o750,parents=False,exist_ok=False)
    paths=[('tools/production/'+name,name) for name in SCRIPTS]+[('infrastructure/production/owned-lifecycle/'+name,name) for name in DOCS]
    sums=[]
    for source,target in paths:
        content=git(repo,'show',revision+':'+source)
        if (repo/source).read_bytes()!=content: raise ValueError('working source differs from approved commit')
        if target.endswith('.service'):
            content=content.replace(b'/opt/rag-assistant/ops/owned_port_guard.py',f'/opt/rag-assistant/ops/owned-lifecycle-{revision}/owned_port_guard.py'.encode()).replace(b'/opt/rag-assistant/ops/owned_stack.py',f'/opt/rag-assistant/ops/owned-lifecycle-{revision}/owned_stack.py'.encode())
        (directory/target).write_bytes(content)
        sums.append(hashlib.sha256(content).hexdigest()+'  '+target+'\n')
    manifest={'source_commit':revision,'install_root':'/opt/rag-assistant/ops/owned-lifecycle-'+revision,'files':[target for _,target in paths],'shared_units_modified':False}
    content=(json.dumps(manifest,indent=2)+'\n').encode();(directory/'ops-manifest.json').write_bytes(content);sums.append(hashlib.sha256(content).hexdigest()+'  ops-manifest.json\n')
    (directory/'SHA256SUMS').write_text(''.join(sums))
    archive=out/('owned-lifecycle-'+revision+'.tar')
    with tarfile.open(archive,'x') as tar:
        for name in [target for _,target in paths]+['ops-manifest.json','SHA256SUMS']:
            info=tar.gettarinfo(str(directory/name),arcname=directory.name+'/'+name)
            info.uid=info.gid=0;info.uname=info.gname='root';info.mode=0o644;info.mtime=0;info.pax_headers={}
            with (directory/name).open('rb') as stream: tar.addfile(info,stream)
    print(json.dumps({'artifact':str(archive),'sha256':hashlib.sha256(archive.read_bytes()).hexdigest(),'sums_sha256':hashlib.sha256((directory/'SHA256SUMS').read_bytes()).hexdigest(),'source_commit':revision}))


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__);parser.add_argument('--repo',type=Path,required=True);parser.add_argument('--revision',required=True);parser.add_argument('--out',type=Path,required=True);args=parser.parse_args()
    build(args.repo,args.revision,args.out)
