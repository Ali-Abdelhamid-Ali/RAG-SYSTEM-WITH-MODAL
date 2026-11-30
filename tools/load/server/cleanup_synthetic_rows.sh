#!/usr/bin/env bash
set -Eeuo pipefail
source /opt/rag-assistant/ops/dc.sh
T=$(date -u +%Y%m%dT%H%M%SZ); O=/opt/rag-assistant/backups/rows-loadtest-$T.jsonl.gz
dc exec -T api python - 2>/dev/null <<'EOF' | gzip > "$O"
import json
from sqlalchemy import text
from scr.DB.database import create_session_factory
s=create_session_factory()()
d={"d":"%@load-test.invalid"}
for t,c in (("rag_mobile_assistant_turns","owner_user_id"),("user_memory_facts","user_id"),("retrieval_results","raven_owner_user_id"),("rag_chat_jobs","owner_user_id")):
    for row in s.execute(text(f"SELECT * FROM {t} WHERE {c} LIKE :d"),d).mappings():
        print(json.dumps({"table":t,"row":{k:(str(v) if v is not None else None) for k,v in row.items()}}, ensure_ascii=False))
EOF
chown ragsvc:ragsvc "$O"; chmod 600 "$O"
echo "backup=$O rows=$(zcat "$O" | wc -l)"; sha256sum "$O" | cut -c1-16
dc exec -T api python - 2>/dev/null <<'EOF'
from sqlalchemy import text
from scr.DB.database import create_session_factory
s=create_session_factory()()
d={"d":"%@load-test.invalid"}
with s.begin():
    for t,c in (("rag_mobile_assistant_turns","owner_user_id"),("user_memory_facts","user_id"),("retrieval_results","raven_owner_user_id"),("rag_chat_jobs","owner_user_id")):
        print(t, "deleted", s.execute(text(f"DELETE FROM {t} WHERE {c} LIKE :d"),d).rowcount)
EOF
