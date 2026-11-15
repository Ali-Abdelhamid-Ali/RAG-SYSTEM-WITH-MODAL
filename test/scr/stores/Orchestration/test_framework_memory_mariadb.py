"""Fresh-process checks against the sentinel-guarded disposable MariaDB only."""
from __future__ import annotations

from datetime import UTC, datetime, timedelta
import json
import os
import subprocess
import sys
import time
from uuid import uuid4

import pytest
from sqlalchemy.orm import sessionmaker

from scr.DB.crud.memory import ChatMemoryRepository
from scr.DB.models.user_memory_fact import UserMemoryFact
from scr.DB.schemas.raven_provenance import RavenMessageRef
from scr.stores.access.backend_client import StudentAccessContext
from test.conftest import SYNTHETIC_MARIADB_HOSTS, SYNTHETIC_SCHEMA_PREFIX


# Both payloads below run in a *fresh interpreter*, outside pytest, so neither
# `pytest.ini`'s suite-wide `--disable-socket` nor the `_loopback_socket_allowance`
# fixture is in force there.  This prelude is what keeps the no-paid-call
# guarantee in the child: it derives the single TCP endpoint the child may
# reach from the configured URL itself and refuses every other `connect()`, so
# the child can reach the disposable database and nothing else -- no model
# provider, no gateway, no Raven.
#
# It replaces a hardcoded `'@rag-nonrag-mariadb/rag_nonrag_test_' in url`
# plus a hardcoded port 3306.  That pin was not protecting the *name*: it kept
# the child's guard consistent with the one target the parent asserted
# against.  But `rag-nonrag-mariadb` is only one of the four transports
# `test/conftest.py` allows and it resolves only inside the `raven-isolated`
# Docker network, so these two tests could run nowhere else -- and on any
# other allowed transport the port literal would have made the guard assert
# against an endpoint the driver never uses.  Deriving host *and* port keeps
# the guarantee exactly as narrow (one resolved address, one port, nothing
# else) on every transport, and keeps the two properties that were really
# being checked: the schema is prefix-guarded, and the host is an approved
# disposable target.
_TRANSPORT_GUARD = r'''
import json,os,socket
from pathlib import Path
from urllib.parse import urlparse
url=json.loads(Path(os.environ['NON_RAG_MARIADB_CONFIG']).read_text())['url']
_parsed=urlparse(url)
assert _parsed.hostname in set(json.loads(os.environ['APPROVED_MARIADB_HOSTS'])),'unapproved disposable host'
assert _parsed.path.lstrip('/').startswith(os.environ['SYNTHETIC_SCHEMA_PREFIX']),'unguarded schema'
_port=_parsed.port or 3306
_allowed=frozenset(info[4][0] for info in socket.getaddrinfo(_parsed.hostname,_port,type=socket.SOCK_STREAM))
assert _allowed
_original=socket.socket.connect
def _database_only(self,address):
 if isinstance(address,tuple):assert address[0] in _allowed and address[1]==_port,'provider transport forbidden'
 return _original(self,address)
socket.socket.connect=_database_only
'''

# The guard's own inputs, so the child reads the approved host set and schema
# prefix from `test/conftest.py` rather than keeping a second copy of either.
_GUARD_ENV = {
    "APPROVED_MARIADB_HOSTS": json.dumps(sorted(SYNTHETIC_MARIADB_HOSTS)),
    "SYNTHETIC_SCHEMA_PREFIX": SYNTHETIC_SCHEMA_PREFIX,
}


_FACT_READ_PROCESS = _TRANSPORT_GUARD + r'''
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from scr.stores.access.backend_client import StudentAccessContext
from scr.stores.Orchestration.langgraph_fact_store import NativeApprovedFactStore
from langgraph.graph import START,END,StateGraph
from langgraph.runtime import Runtime
from typing import TypedDict
factory=sessionmaker(create_engine(url))
owner=StudentAccessContext('synthetic.student@example.invalid','student',())
def store(user=owner,site='synthetic.test'):
 return NativeApprovedFactStore(factory,access=user,site=site,channel_id='fresh-other-thread')
bound=store()
class State(TypedDict): facts:list[str]
def load(state:State,runtime:Runtime):
 return {'facts':[item.key for item in runtime.store.search(bound.namespace,limit=24)]}
builder=StateGraph(State);builder.add_node('facts',load);builder.add_edge(START,'facts');builder.add_edge('facts',END)
result=builder.compile(store=bound).invoke({'facts':[]})
assert sorted(result['facts'])==sorted(json.loads(os.environ['EXPECTED_FACT_IDS']))
other=store(StudentAccessContext('synthetic.reviewer@example.invalid','student',()))
assert other.search(other.namespace)==[]
elsewhere=store(site='another.test');assert elsewhere.search(elsewhere.namespace)==[]
try: other.search(bound.namespace)
except PermissionError: pass
else: raise AssertionError('cross-owner capability accepted')
print(json.dumps({'facts':result['facts'],'provider_calls':0,'fresh_process':True}))
'''


@pytest.mark.non_rag_mariadb
def test_approved_fact_store_survives_process_restart_and_reflects_revocation(
    migrated_native_schema, synthetic_mariadb_target,
):
    """Use API-owned approval/expiry/deletion, then new interpreter + real graph."""
    # The two properties this destructive, fresh-interpreter test depends on.
    # Neither pins a transport: `_TRANSPORT_GUARD` re-derives and re-checks
    # both inside the child, whichever approved transport is configured.
    assert synthetic_mariadb_target.host in SYNTHETIC_MARIADB_HOSTS
    assert synthetic_mariadb_target.database.startswith(SYNTHETIC_SCHEMA_PREFIX)
    factory = sessionmaker(migrated_native_schema)
    owner = StudentAccessContext('synthetic.student@example.invalid', 'student', ())
    first, second = uuid4(), uuid4()
    with factory() as session, session.begin():
        for fact_id in (first, second):
            ChatMemoryRepository(session).add_native_approved_fact(
                access=owner, fact_id=fact_id, content='Synthetic approved preference.',
                source=RavenMessageRef(owner_user_id=owner.user_id, site='synthetic.test',
                    channel_id='original-thread', message_id=f'source-{fact_id.hex}'),
            )
    def fresh_read(ids):
        env = dict(os.environ, **_GUARD_ENV, EXPECTED_FACT_IDS=json.dumps([str(value) for value in ids]))
        result = subprocess.run([sys.executable, '-c', _FACT_READ_PROCESS], env=env,
            capture_output=True, text=True, timeout=45)
        assert result.returncode == 0, result.stderr
        return json.loads(result.stdout)
    assert len(fresh_read((first, second))['facts']) == 2
    # The expiry is given at approval, the only live writer of it since
    # ``set_native_fact_expiry`` (no caller) was removed on 2026-10-11: a third
    # fact is approved with a one-second expiry and must be filtered once it
    # passes, while the row itself stays stored (expired, not deleted).
    expiring = uuid4()
    expiry = datetime.now(UTC) + timedelta(seconds=1)
    with factory() as session, session.begin():
        repository = ChatMemoryRepository(session)
        repository.add_native_approved_fact(
            access=owner, fact_id=expiring, content='Synthetic approved preference.', expires_at=expiry,
            source=RavenMessageRef(owner_user_id=owner.user_id, site='synthetic.test',
                channel_id='original-thread', message_id=f'source-{expiring.hex}'),
        )
        repository.delete_native_fact(access=owner, site='synthetic.test', fact_id=first)
        repository.delete_native_fact(access=owner, site='synthetic.test', fact_id=second)
    time.sleep(max(0, (expiry - datetime.now(UTC)).total_seconds()) + 0.05)
    with factory() as session:
        assert session.get(UserMemoryFact, expiring) is not None
    assert fresh_read(())['facts'] == []

_MEMORY_PROCESS = _TRANSPORT_GUARD + r'''
from datetime import UTC,datetime,timedelta
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from scr.stores.access.backend_client import StudentAccessContext
from scr.integrations.raven_native_source import VerifiedRavenSource
from scr.stores.Orchestration.memory_store import SQLChatMemoryOrchestrator
from scr.stores.Orchestration.native_checkpoint import NativeMySQLCheckpoints,memory_thread_id
from scr.stores.Orchestration.native_langgraph_memory import NativeLangGraphMemory
engine=create_engine(url,pool_size=2,max_overflow=0)
factory=sessionmaker(engine);resources=NativeMySQLCheckpoints(factory)
from sqlalchemy import text
with engine.connect() as connection:
 before=connection.connection.driver_connection.get_autocommit();original_connection_id=id(connection.connection.driver_connection)
 baseline_collations=tuple(connection.execute(text('SELECT @@collation_server,@@collation_database,@@collation_connection')).one())
 # SET NAMES defaults vary by server version/configuration; test the baseline behavior,
 # not one collation name: https://mariadb.com/docs/server/server-management/variables-and-modes/server-system-variables#character_set_collations
 assert connection.execute(text("SELECT 'Case' = 'case'")).scalar()==1
with resources.open() as saver:
 assert id(saver.conn)==original_connection_id and saver.conn.get_autocommit() is True
with engine.connect() as connection:
 assert id(connection.connection.driver_connection)==original_connection_id
 assert connection.connection.driver_connection.get_autocommit()==before==False
 assert tuple(connection.execute(text('SELECT @@collation_server,@@collation_database,@@collation_connection')).one())==baseline_collations
 # Ordinary SQL must still roll back after the checkpoint autocommit scope.
 connection.execute(text("INSERT INTO rag_nonrag_test_sentinel(id,purpose) VALUES(99,'rollback-proof')"))
with engine.connect() as connection:
 assert connection.execute(text('SELECT COUNT(*) FROM rag_nonrag_test_sentinel WHERE id=99')).scalar()==0
args=json.loads(os.environ['MEMORY_PROCESS_INPUT'])
if args.get('setup'):
 resources.setup()
 from typing import TypedDict
 from langgraph.graph import StateGraph,START,END
 class CaseState(TypedDict):
  channel:str
  CHANNEL:str
  unicode_text:str
 builder=StateGraph(CaseState);builder.add_node('identity',lambda state:state);builder.add_edge(START,'identity');builder.add_edge('identity',END)
 with resources.open() as saver:
  builder.compile(checkpointer=saver).invoke({'channel':'lower-channel-value','CHANNEL':'UPPER-channel-value','unicode_text':'ذاكرة الطالب 👁️ — Ω'}, {'configurable':{'thread_id':'case-sensitive-channel-test'}},durability='sync')
if args.get('setup'):
 from langgraph.checkpoint.base import empty_checkpoint
 with resources.open() as saver:
  for namespace in ('Case','case'):
   checkpoint=empty_checkpoint();checkpoint['channel_values']={'unicode_data':['ذاكرة 👁️',namespace]};checkpoint['channel_versions']={'unicode_data':'1'}
   saver.put({'configurable':{'thread_id':'namespace-case-proof','checkpoint_ns':namespace}},checkpoint,{'source':'input','step':0},{'unicode_data':'1'})
with resources.open() as saver:
 for namespace in ('Case','case'):
  configuration={'configurable':{'thread_id':'namespace-case-proof','checkpoint_ns':namespace}}
  assert saver.get(configuration)['channel_values']['unicode_data']==['ذاكرة 👁️',namespace]
  assert len(list(saver.list(configuration)))==1
 case_state=saver.get({'configurable':{'thread_id':'case-sensitive-channel-test'}})['channel_values']
 assert case_state['channel']=='lower-channel-value' and case_state['CHANNEL']=='UPPER-channel-value'
 assert case_state['unicode_text']=='ذاكرة الطالب 👁️ — Ω'

resources.check_ready()
owner=args.get('owner','synthetic.student@example.invalid');site=args.get('site','synthetic.test');channel=args.get('channel','memory-thread');epoch=args.get('epoch',1)
thread=memory_thread_id(owner_user_id=owner,site=site,channel_id=channel,selection_epoch=epoch)
with resources.open() as saver:
 previous=saver.get({'configurable':{'thread_id':thread}})
 previous_ids=[m.id for m in previous['channel_values']['messages']] if previous else []
 assert previous_ids==args['expected_previous'],(previous_ids,args['expected_previous'])
def source(row,index):
 now=datetime(2026,10,5,tzinfo=UTC)
 return VerifiedRavenSource(owner_user_id=owner,assigned_bot_id='bot-a',site=site,
  conversation_channel_id=channel,message_channel_id=channel,source_title=None,
  channel_created_at=now,channel_last_activity_at=now,last_activity_is_creation_fallback=False,
  message_id=row[0],content=row[2],message_created_at=now+timedelta(seconds=index),role=row[1],
  source_key='a'*64,source_revision=row[3] if len(row)>3 else 1)
result=NativeLangGraphMemory(session_factory=factory,checkpoints=resources,renderer=SQLChatMemoryOrchestrator(token_budget=6000)).assemble(
 access=StudentAccessContext(owner,'student',()),site=site,channel_id=channel,selection_epoch=epoch,
 sources=tuple(source(row,i) for i,row in enumerate(args['sources'])),summary=args.get('summary'),
 summary_version=args.get('summary_version',0),summary_watermark=args.get('summary_watermark'))
with engine.connect() as first, engine.connect() as second:
 connections=(first,second)
 assert original_connection_id in {id(connection.connection.driver_connection) for connection in connections}
 for connection in connections:
  assert connection.connection.driver_connection.get_autocommit()==before==False
  assert tuple(connection.execute(text('SELECT @@collation_server,@@collation_database,@@collation_connection')).one())==baseline_collations
with resources.open() as saver:
 saved=saver.get({'configurable':{'thread_id':thread}})
 current_ids=[m.id for m in saved['channel_values']['messages']]
 assert current_ids==[row[0] for row in args['sources']]
 for checkpoint in saver.list(None):
  assert 'FACT_NEVER_CHECKPOINT' not in repr(checkpoint.checkpoint)
assert 'FACT_NEVER_CHECKPOINT' in result.additional_system_instruction if owner=='synthetic.student@example.invalid' and site=='synthetic.test' else 'FACT_NEVER_CHECKPOINT' not in result.additional_system_instruction
print(json.dumps({'previous_ids':previous_ids,'current_ids':current_ids,'prior_messages':result.prior_messages,
 'summary_occurrences':result.additional_system_instruction.count('SUMMARY_OLD_SENTINEL'),
 'autocommit_restored':True,'provider_calls':0,'thread':thread}))
'''


@pytest.mark.non_rag_mariadb
def test_native_checkpoint_restart_authority_purge_epoch_and_connection_isolation(
    migrated_native_schema, synthetic_mariadb_target,
):
    from sqlalchemy import inspect, text
    from scr.stores.Orchestration.native_checkpoint import memory_thread_id

    assert synthetic_mariadb_target.host in SYNTHETIC_MARIADB_HOSTS
    assert synthetic_mariadb_target.database.startswith(SYNTHETIC_SCHEMA_PREFIX)
    # `migrated_native_schema` resets the Alembic-owned native tables, but the
    # LangGraph `checkpoints*` ledger is created by `resources.setup()` inside
    # the child process and is owned by neither Alembic nor the fixture, so
    # nothing ever cleaned it.  Each run of this test appends two more
    # `namespace-case-proof` rows under a case-insensitive collation, so the
    # "exactly one checkpoint per namespace" assertion in `_MEMORY_PROCESS`
    # held only against a virgin schema (CI creates one per job) and failed on
    # every later run against a reused one.  Start from a known-empty ledger.
    with migrated_native_schema.begin() as connection:
        for table in ('checkpoint_writes', 'checkpoint_blobs', 'checkpoints'):
            if inspect(connection).has_table(table):
                connection.execute(text(f'DELETE FROM {table}'))
    factory = sessionmaker(migrated_native_schema)
    owner = StudentAccessContext('synthetic.student@example.invalid', 'student', ())
    with factory() as session, session.begin():
        ChatMemoryRepository(session).add_native_approved_fact(
            access=owner, fact_id=uuid4(), content='FACT_NEVER_CHECKPOINT',
            source=RavenMessageRef(owner_user_id=owner.user_id, site='synthetic.test',
                channel_id='facts-origin', message_id='fact-source'),
        )
    def invoke(**values):
        result = subprocess.run([sys.executable, '-c', _MEMORY_PROCESS],
            env=dict(os.environ, **_GUARD_ENV, MEMORY_PROCESS_INPUT=json.dumps(values)),
            capture_output=True, text=True, timeout=60)
        assert result.returncode == 0, result.stderr
        return json.loads(result.stdout)
    def assert_absent_raw(*needles):
        with migrated_native_schema.connect() as connection:
            for table in ('checkpoints', 'checkpoint_blobs', 'checkpoint_writes'):
                for row in connection.execute(text(f'SELECT * FROM {table}')):
                    raw = b' '.join(value if isinstance(value, bytes) else str(value).encode() for value in row)
                    assert all(needle.encode() not in raw for needle in needles)
    q1 = ['q1', 'user', 'OLD_MESSAGE_SENTINEL']
    a1 = ['a1', 'assistant', 'Trusted Q1 answer']
    q2 = ['q2', 'user', 'سؤال متابعة عربي 👁️ — Ω']
    summary = dict(summary='SUMMARY_OLD_SENTINEL', summary_version=1, summary_watermark='a1')
    invoke(setup=True, expected_previous=[], sources=[q1])
    # Another process must restore the prior persisted q1 before reconciliation.
    result = invoke(expected_previous=['q1'], sources=[q1, a1, q2], **summary)
    assert result['prior_messages'] == [['user', q1[2]], ['assistant', a1[2]]]
    assert result['summary_occurrences'] == 1
    result = invoke(expected_previous=['q1', 'a1', 'q2'], sources=[q1, a1, q2], **summary)
    assert result['current_ids'] == ['q1', 'a1', 'q2']
    edited = ['q1', 'user', 'Corrected message', 2]
    invoke(expected_previous=['q1', 'a1', 'q2'], sources=[edited, a1, q2])
    assert_absent_raw('OLD_MESSAGE_SENTINEL', 'SUMMARY_OLD_SENTINEL', 'FACT_NEVER_CHECKPOINT')
    invoke(expected_previous=['q1', 'a1', 'q2'], sources=[q2])
    assert_absent_raw('Corrected message', 'Trusted Q1 answer', 'FACT_NEVER_CHECKPOINT')
    # Independent scope capabilities cannot load this conversation's history.
    for scope in ({'owner': 'synthetic.reviewer@example.invalid'}, {'site': 'another.test'}, {'channel': 'another-thread'}):
        invoke(expected_previous=[], sources=[['isolated-q', 'user', 'Independent scope']], **scope)
    future = invoke(epoch=2, expected_previous=[], sources=[['epoch2-q', 'user', 'New selected material']])
    original_thread = memory_thread_id(owner_user_id=owner.user_id, site='synthetic.test', channel_id='memory-thread', selection_epoch=1)
    with migrated_native_schema.connect() as connection:
        for table in ('checkpoints', 'checkpoint_blobs', 'checkpoint_writes'):
            assert connection.execute(text(f'SELECT COUNT(*) FROM {table} WHERE thread_id=:thread'), {'thread': original_thread}).scalar() == 0
    # An older accepted request must not delete a newer epoch's durable history.
    invoke(epoch=1, expected_previous=[], sources=[q2])
    with migrated_native_schema.connect() as connection:
        assert connection.execute(text('SELECT COUNT(*) FROM checkpoints WHERE thread_id=:thread'), {'thread': future['thread']}).scalar() > 0
    # Fresh restart on future scope still sees only its authorized source.
    invoke(epoch=2, expected_previous=['epoch2-q'], sources=[['epoch2-q', 'user', 'New selected material']])
    assert_absent_raw('FACT_NEVER_CHECKPOINT', 'OLD_MESSAGE_SENTINEL', 'SUMMARY_OLD_SENTINEL')
