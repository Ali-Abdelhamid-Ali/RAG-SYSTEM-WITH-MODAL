"""Create the legacy harness's synthetic User stub only in the exact local test DB."""
import argparse,json,os,stat
from pathlib import Path
from sqlalchemy import create_engine,inspect,text
from sqlalchemy.engine import make_url
from .provision import TEST_DATABASE

def bootstrap(path,confirmation):
    p=Path(path)
    if confirmation!='synthetic-only' or not p.is_absolute() or any(x.is_symlink() for x in [p,*p.parents]):raise ValueError('test_config_denied')
    info=p.stat()
    if info.st_uid!=os.getuid() or info.st_mode&0o077 or not stat.S_ISREG(info.st_mode) or info.st_size>8192:raise ValueError('test_config_denied')
    value=json.loads(p.read_text());url=make_url(value['url'])
    if set(value)!={'url'} or url.drivername!='mysql+pymysql' or url.host!='127.0.0.1' or url.port!=18406 or url.database!=TEST_DATABASE:raise ValueError('test_database_denied')
    engine=create_engine(url,hide_parameters=True)
    try:
        with engine.begin() as c:
            if not inspect(c).has_table('rag_nonrag_test_sentinel'):raise ValueError('sentinel_missing')
            if c.execute(text('SELECT purpose FROM rag_nonrag_test_sentinel WHERE id=1')).scalar_one_or_none()!='synthetic-only':raise ValueError('sentinel_denied')
            if not inspect(c).has_table('tabUser'):
                c.execute(text('CREATE TABLE `tabUser` (name VARCHAR(140) COLLATE utf8mb4_unicode_ci NOT NULL PRIMARY KEY) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci'))
            columns=inspect(c).get_columns('tabUser')
            if len(columns)!=1 or columns[0]['name']!='name' or columns[0]['type'].length!=140:raise ValueError('synthetic_user_shape_denied')
        return {'state':'SYNTHETIC_TEST_HARNESS_READY','database':TEST_DATABASE,'production_database_touched':False}
    finally:engine.dispose()
if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__);parser.add_argument('--config',required=True);parser.add_argument('--confirm',required=True);args=parser.parse_args()
    try:print(json.dumps(bootstrap(args.config,args.confirm)))
    except Exception as error:print(json.dumps({'state':'STOP','error_type':type(error).__name__}));raise SystemExit(2)
