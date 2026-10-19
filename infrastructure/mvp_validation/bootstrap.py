import json
import os
from pathlib import Path
from tools.dev.provision_non_rag_mariadb import _create_schema
url = 'mysql+pymysql://root:synthetic-compose-only@rag-nonrag-mariadb:3306/rag_nonrag_test_compose'
_create_schema(url, 'rag_nonrag_test_compose')
p = Path('/state/mariadb.json')
p.write_text(json.dumps({'url': url}))
os.chmod(p, 0o600)
print('Disposable schema, sentinel, tabUser and private configuration created.')
