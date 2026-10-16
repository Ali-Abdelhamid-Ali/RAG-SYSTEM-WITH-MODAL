"""Synthetic fixtures and explicit root-run model verification. No deployment."""
from __future__ import annotations
import argparse
from dataclasses import asdict, replace
from datetime import datetime, timezone
import hashlib
import json
import math
import os
from pathlib import Path
import re
import time
from uuid import uuid4

PROJECT = 'rag-fastapi-modal-20261016'
ROOT = Path(__file__).resolve().parents[2]
PDF = ROOT / 'test/fixtures/arabic_numeric_bidi/fpdf-numeric-english.pdf'
PDF_SHA = '438e2e51d46ac806980f80f17510941c13bc26276e6c4f7220b3640366463d97'
TEXTS = ['SYNTHETIC TEST ONLY. Dose is 12.5 mg, not 125 mg.',
         'SYNTHETIC TEST ONLY. Range 70-110 mg/dL, 25%, ratio 3:1.']
QUESTION = 'According to the synthetic test document, is the dose 12.5 mg or 125 mg?'
class Refused(Exception): pass

def require(ok):
    if not ok: raise Refused()


def write_new(path: Path, value):
    raw = value if isinstance(value, bytes) else json.dumps(value, ensure_ascii=False, sort_keys=True, indent=2).encode()
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, 'wb') as out:
        out.write(raw); out.flush(); os.fsync(out.fileno())


def offline(directory: Path, run_id: str):
    require(re.fullmatch(r'synthetic-[a-z0-9-]{1,48}', run_id) is not None)
    require(directory.is_absolute() and not directory.exists())
    raw = PDF.read_bytes(); require(hashlib.sha256(raw).hexdigest() == PDF_SHA)
    directory.mkdir(mode=0o700, parents=True)
    fixture = {'schema':'fastapi-modal-synthetic-fixture/1', 'project':PROJECT, 'run_id':run_id,
               'synthetic':True, 'native_university':False, 'site':'raven.localhost',
               'owner_user_id':'fastapi-modal-synthetic-20261016@example.invalid',
               'course':'synthetic-course-20261016', 'chapter':'synthetic-chapter-20261016',
               'lesson':'synthetic-lesson-20261016', 'channel':'synthetic-assistant-20261016',
               'question_message_id':run_id+'-question', 'question':QUESTION,
               'texts':TEXTS, 'pdf':{'path':'synthetic-numeric-control.pdf','sha256':PDF_SHA,
               'source':'test/fixtures/arabic_numeric_bidi/fpdf-numeric-english.pdf',
               'page_provenance':'must be established by actual extractor; not fabricated here'},
               'deployment':False, 'model_calls':0, 'index_calls':0,
               'required_before_live_job':['bridge HTTP fixture authoritative owner/enrollment/catalog mappings',
               'published active library version and real index receipt', 'scoped counter snapshot before/after repeat']}
    write_new(directory/'synthetic-numeric-control.pdf', raw)
    write_new(directory/'fixture.json', fixture)
    return {'status':'OFFLINE_FIXTURE_READY_NOT_INDEXED', 'run_id':run_id, 'files':2, 'model_calls':0}


def vectors(rows):
    require(len(rows)==len(TEXTS))
    norms=[]
    for row in rows:
        require(len(row)==1024 and all(type(x) in (int,float) and math.isfinite(x) for x in row))
        norm=math.sqrt(sum(x*x for x in row)); require(abs(norm-1)<0.02); norms.append(norm)
    return {'count':len(rows),'dimensions':1024,'norms':norms}


def fixture_read(path):
    value=json.loads(Path(path).read_text())
    require(value.get('schema')=='fastapi-modal-synthetic-fixture/1' and value.get('project')==PROJECT
            and value.get('synthetic') is True and value.get('native_university') is False
            and value.get('texts')==TEXTS and value.get('question')==QUESTION)
    expected={'site':'raven.localhost','owner_user_id':'fastapi-modal-synthetic-20261016@example.invalid',
              'course':'synthetic-course-20261016','chapter':'synthetic-chapter-20261016',
              'lesson':'synthetic-lesson-20261016','channel':'synthetic-assistant-20261016'}
    require(all(value.get(key)==actual for key,actual in expected.items()))
    require(isinstance(value.get('run_id'),str) and re.fullmatch(r'synthetic-[a-z0-9-]{1,48}',value['run_id']) is not None)
    require(value.get('question_message_id')==value['run_id']+'-question')
    require(value.get('pdf',{}).get('path')=='synthetic-numeric-control.pdf' and value['pdf'].get('sha256')==PDF_SHA)
    return value


def isolated_runtime():
    from urllib.parse import urlsplit
    require(os.getenv('VALIDATION_PROJECT')==PROJECT)
    require(not os.getenv('RAVEN_MODEL_COST_LEDGER_PATH','').strip())
    require(os.getenv('RAVEN_EVALUATION_BUDGET_V2_ENABLED','false').lower()=='false')
    p=urlsplit(os.environ['MODEL_GATEWAY_URL'])
    require(p.scheme=='http' and p.hostname=='gateway' and not p.username and not p.password
            and not p.query and not p.fragment and p.path in ('','/'))
    require(os.getenv('RAVEN_CHAT_SITE')=='raven.localhost')
    require(os.getenv('PYTHON_DOTENV_DISABLED','').lower() in ('1','true'))


def hybrid_check(value,dense_rows):
    require(value.model_revision=='5617a9f61b028005a4858fdac845db406aefb181')
    info=vectors([row.dense for row in value.embeddings])
    for row in value.embeddings:
        require(bool(row.sparse_indices) and len(row.sparse_indices)==len(row.sparse_values) and len(set(row.sparse_indices))==len(row.sparse_indices))
        require(all(type(x) is int and x>=0 for x in row.sparse_indices))
        require(all(math.isfinite(x) and x>=0 for x in row.sparse_values))
    require(len(dense_rows)==len(value.embeddings))
    max_difference=max(abs(a-b) for dense,row in zip(dense_rows,value.embeddings) for a,b in zip(dense,row.dense))
    # Same pinned model, same text and query mode: allow float32 accumulation noise only.
    require(max_difference<=1e-5)
    return {**info,'model_revision':value.model_revision,'sparse_counts':[len(x.sparse_indices) for x in value.embeddings],
            'dense_parity_max_absolute_difference':max_difference,'dense_parity_tolerance':1e-5}


def rerank_check(value):
    require(len(value.scores)==len(TEXTS) and all(math.isfinite(x) for x in value.scores))
    require(value.model_revision=='953dc6f6f85a1b2dbfca4c34a2796e7dde08d41e')
    require(value.scores[0]>value.scores[1])
    return {'count':len(value.scores),'scores':list(value.scores),'model_revision':value.model_revision,'expected_top_index':0,'top_index':0}


def main(argv=None):
    import subprocess
    import sys
    args=list(sys.argv[1:] if argv is None else argv)
    if args and args[0] != 'offline':
        # Separate explicit runtime process: offline never imports application modules.
        require(os.getenv('PYTHON_DOTENV_DISABLED','').lower() in ('1','true'))
        if args[0] != 'extract':
            require('--owner-approved-live' in args)
            isolated_runtime()
        return subprocess.run([sys.executable,'-m','tools.fastapi_modal_validation.runtime',*args],check=False).returncode
    p=argparse.ArgumentParser();p.add_argument('phase',choices=['offline'])
    p.add_argument('--directory',type=Path,required=True);p.add_argument('--run-id',default='synthetic-modal-20261016')
    a=p.parse_args(args)
    try:
        print(json.dumps(offline(a.directory,a.run_id),sort_keys=True));return 0
    except Exception as error:
        print(json.dumps({'status':'STOP_NO_RETRY','error_type':type(error).__name__}));return 2
