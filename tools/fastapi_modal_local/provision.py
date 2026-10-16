"""Generate a fresh private synthetic fixture directory. Never executes Docker."""
import argparse
import json
import os
from pathlib import Path
import re
import secrets

PROJECT='rag-fastapi-modal-20261016'
APP_DATABASE='rag_fastapi_modal_20261016'
TEST_DATABASE='rag_nonrag_test_fastapi_modal_20261016'
IMAGE=re.compile(r'(?:[A-Za-z0-9][A-Za-z0-9./:_-]*@)?sha256:[a-f0-9]{64}\Z')
def write(path,value):
    fd=os.open(path,os.O_WRONLY|os.O_CREAT|os.O_EXCL|os.O_NOFOLLOW,0o600)
    with os.fdopen(fd,'w') as f:f.write(value);f.flush();os.fsync(f.fileno())
def generate(directory,images):
    p=Path(directory)
    if not p.is_absolute() or any(x.is_symlink() for x in [p,*p.parents]) or any(not IMAGE.fullmatch(v) for v in images.values()):raise ValueError('invalid_local_fixture_arguments')
    p.mkdir(mode=0o700,parents=False,exist_ok=False)
    password=secrets.token_hex(24);root_password=secrets.token_hex(24)
    write(p/'mariadb.env',f'MARIADB_ROOT_PASSWORD={root_password}\nMARIADB_DATABASE={APP_DATABASE}\nMARIADB_USER=rag_local\nMARIADB_PASSWORD={password}\n')
    write(p/'mariadb-init.sql',f"CREATE DATABASE IF NOT EXISTS `{TEST_DATABASE}`;\nGRANT ALL PRIVILEGES ON `{TEST_DATABASE}`.* TO 'rag_local'@'%';\nCREATE TABLE `{TEST_DATABASE}`.`tabUser` (name VARCHAR(140) COLLATE utf8mb4_unicode_ci NOT NULL PRIMARY KEY) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;\nCREATE TABLE `{TEST_DATABASE}`.`rag_nonrag_test_sentinel` (id INT PRIMARY KEY,purpose VARCHAR(32) NOT NULL);\nINSERT INTO `{TEST_DATABASE}`.`rag_nonrag_test_sentinel` VALUES (1,'synthetic-only');\n")
    write(p/'test-mariadb.json',json.dumps({'url':f'mysql+pymysql://rag_local:{password}@127.0.0.1:18406/{TEST_DATABASE}'})+'\n')
    write(p/'app-db.env',f'DATABASE_CONNECTION_MODE=direct\nDATABASE_URL=mysql+pymysql://rag_local:{password}@mariadb:3306/{APP_DATABASE}\nPYTHON_DOTENV_DISABLED=1\nLANGSMITH_TRACING=false\nLANGCHAIN_TRACING=false\nLANGSMITH_TRACING_V2=false\nLANGCHAIN_TRACING_V2=false\nRAG_TRACE_EXPORT_ENABLED=false\n')
    write(p/'compose.env','LOCAL_FIXTURE_DIR='+str(p)+'\n'+''.join(f'LOCAL_{k.upper()}_IMAGE={v}\n' for k,v in images.items()))
    return {'project':PROJECT,'directory':str(p),'app_database':APP_DATABASE,'test_database':TEST_DATABASE,'credentials_printed':False,'docker_executed':False}
def main():
    parser=argparse.ArgumentParser(description=__doc__);parser.add_argument('--directory',required=True)
    for name in ('mariadb','qdrant','redis'):parser.add_argument('--'+name+'-image',required=True)
    a=parser.parse_args();return generate(a.directory,{k:getattr(a,k+'_image') for k in ('mariadb','qdrant','redis')})
if __name__=='__main__':
    try:print(json.dumps(main(),sort_keys=True))
    except Exception as e:print(json.dumps({'status':'STOP','error_type':type(e).__name__}));raise SystemExit(2)
