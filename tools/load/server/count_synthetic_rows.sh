#!/usr/bin/env bash
# Count rows left by synthetic load-test students (*@load-test.invalid) in every owner/user column. Read-only.
set -Eeuo pipefail
source /opt/rag-assistant/ops/dc.sh
dc exec -T api python - <<'EOF'
from sqlalchemy import text
from scr.DB.database import create_session_factory
s=create_session_factory()()
cols=s.execute(text("SELECT table_name, column_name FROM information_schema.columns WHERE table_schema=DATABASE() AND data_type IN ('varchar','char','text') AND (column_name LIKE '%owner%' OR column_name LIKE '%user_id%' OR column_name='user')")).all()
for t,c in cols:
    n=s.execute(text(f"SELECT COUNT(*) FROM `{t}` WHERE `{c}` LIKE :d"),{"d":"%@load-test.invalid"}).scalar()
    if n: print(t,c,n)
s.close()
EOF
