"""Offline public-artifact/graph gate; never invokes ingestion or embedding."""
import argparse
import hashlib
import json
import os
import posixpath
import stat
import sys
from pathlib import Path

from scr.stores.library.ingestion_construction import (
    SemanticConfigurationMismatch,
    build_configured_library_ingestion_graph,
)

REVISION='5617a9f61b028005a4858fdac845db406aefb181'
SHA256='21106b6d7dab2952c1d496fb21d5dc9db75c28ed361a05f5020bbba27810dd08'
SIZE=17098108
PATH='/run/rag-public/bge-m3-tokenizer.json'
class Refused(Exception):pass
class NeverDispatch:
    def embed_texts(self,*_args,**_kwargs):raise Refused('unexpected_embedding')

def checked_artifact(path=PATH):
    path=Path(path)
    if not path.is_absolute()or any(p.is_symlink()for p in (path,*path.parents)):raise Refused('artifact_path')
    fd=os.open(path,os.O_RDONLY|os.O_NOFOLLOW)
    try:
        before=os.fstat(fd)
        if not stat.S_ISREG(before.st_mode)or before.st_size!=SIZE:raise Refused('artifact_size')
        with os.fdopen(fd,'rb',closefd=False)as stream:raw=stream.read(SIZE+1)
        after=os.fstat(fd)
        if len(raw)!=SIZE or hashlib.sha256(raw).hexdigest()!=SHA256 or (before.st_ino,before.st_mtime_ns,before.st_size)!=(after.st_ino,after.st_mtime_ns,after.st_size):raise Refused('artifact_sha')
    finally:os.close(fd)
    return str(path)

def settings_values(path):
    return dict(chunking_mode='semantic',tokenizer_revision=REVISION,tokenizer_sha256=SHA256,tokenizer_path=path,legacy_distance_configured=False,document_timeout_seconds='600',min_tokens='64',max_tokens='256',breakpoint_threshold_type='percentile',breakpoint_threshold_amount='95',buffer_size='1')

def check(*,startup=False,path=PATH):
    # Validate public bytes before importing framework/pipeline definitions.
    checked_artifact(path)
    expected=settings_values(path)
    try:
        build_configured_library_ingestion_graph(
            hybrid_embedder=NeverDispatch(), embedding_timeout_seconds=660,
            settings_values=None if startup else expected, expected_settings=expected,
        )
    except SemanticConfigurationMismatch:
        raise Refused('semantic_policy') from None
    return {'state':'SEMANTIC_PUBLIC_ARTIFACT_GRAPH_READY_NO_MODELS','tokenizer_sha256':SHA256,'tokenizer_revision':REVISION,'max_tokens':256,'min_tokens_advisory':64,'model_calls':0}

def check_binding(config,artifact):
    # Parse effective Compose only in memory. Never print its environment/key material.
    if not isinstance(artifact,str)or not artifact.startswith('/')or any(c in artifact for c in ('\n','\r','\x00')):raise Refused('artifact_binding')
    worker=config['services']['library-worker']
    mounts=[v for v in worker['volumes']if isinstance(v,dict)and v.get('target')==PATH]
    if len(mounts)!=1:raise Refused('artifact_binding')
    mount=mounts[0]
    if mount.get('type')!='bind'or mount.get('read_only')is not True or not isinstance(mount.get('source'),str)or not mount['source'].startswith('/')or posixpath.normpath(mount['source'])!=posixpath.normpath(artifact):raise Refused('artifact_binding')
    return {'state':'SEMANTIC_EFFECTIVE_COMPOSE_ARTIFACT_BOUND'}

def main():
    parser=argparse.ArgumentParser();m=parser.add_mutually_exclusive_group(required=True);m.add_argument('--check-only',action='store_true');m.add_argument('--exec-worker',action='store_true');m.add_argument('--binding-only',action='store_true');parser.add_argument('--artifact');a=parser.parse_args()
    if a.exec_worker:
        print(json.dumps({'state': 'STOP_SEMANTIC_DEPLOYMENT_GATE', 'error_class': 'legacy_worker_retired'}))
        return 2
    try:
        if a.binding_only:
            raw=sys.stdin.buffer.read(1024*1024+1)
            if len(raw)>1024*1024:raise Refused('compose_input_cap')
            result=check_binding(json.loads(raw),a.artifact)
        else:result=check(startup=a.exec_worker)
    except Exception as error:  # noqa: BLE001 -- report only fixed exception class, never artifact content
        print(json.dumps({'state':'STOP_SEMANTIC_DEPLOYMENT_GATE','error_class':type(error).__name__}));return 2
    print(json.dumps(result),flush=True)
    return 0
if __name__=='__main__':raise SystemExit(main())
