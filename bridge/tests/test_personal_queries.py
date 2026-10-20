"""Relational restrictions precede aggregation; export capability is revocable."""
import ast
import importlib
from pathlib import Path
import pytest
from bridge.tests.v2_double import site as site


def test_export_context_resets_on_exception_and_nested_scope(site):
    q=importlib.import_module('raven_chat_bridge.personal_queries')
    assert q._EXPORT.get() is False
    with pytest.raises(RuntimeError):
        with q.export_scope():
            assert q._EXPORT.get() is True
            with q.export_scope():assert q._EXPORT.get() is True
            assert q._EXPORT.get() is True
            raise RuntimeError()
    assert q._EXPORT.get() is False


def test_query_clones_have_no_unscoped_qb_root_or_foreign_id_materialization():
    tree=ast.parse((Path(__file__).parents[1]/'raven_chat_bridge/personal_queries.py').read_text())
    for fn in tree.body:
        if not isinstance(fn,ast.FunctionDef):continue
        is_rpc=any(isinstance(d,ast.Call) and ast.unparse(d.func)=='frappe.whitelist' for d in fn.decorator_list)
        if not is_rpc and fn.name not in {'notifications_get_mention_notifications','notifications_get_reaction_notifications'}:continue
        if fn.name=='notifications_get_notifications':
            calls={ast.unparse(n.func) for n in ast.walk(fn) if isinstance(n,ast.Call)}
            assert {'notifications_get_mention_notifications','notifications_get_reaction_notifications'}<=calls
            continue
        assert any(isinstance(n,ast.Call) and isinstance(n.func,ast.Name) and n.func.id=='scoped_from' for n in ast.walk(fn)),fn.name
        assert not any(isinstance(n,ast.Call) and ast.unparse(n.func)=='frappe.qb.from_' for n in ast.walk(fn)),fn.name


def test_export_does_not_rewrite_native_serialization_or_impersonate():
    text=(Path(__file__).parents[1]/'raven_chat_bridge/personal_generic.py').read_text()
    assert 'with queries.export_scope()' in text
    assert 'reportview._export_query' in text and 'reportview.run_report_view_export_job' in text
    assert 'set_user(' not in text and 'csv.writer' not in text


@pytest.fixture
def authority_fixture(site,monkeypatch):
    """Synthetic rows; actual typed binding/conversation/File guards, not native ORM."""
    from types import SimpleNamespace as NS
    import sqlite3
    q=importlib.import_module('raven_chat_bridge.personal_queries')
    files=importlib.import_module('raven_chat_bridge.personal_files')
    subjects=importlib.import_module('raven_chat_bridge.personal_subjects')
    assistant='ec94dc8b-02a3-48b1-a844-753b6484c660'
    bot='7be6cdd8-62fb-4841-9001-b6856919997b'
    conversation='a44ec6ef-e8bc-40dc-8564-dcd5b89e52d5'
    binding=NS(doctype=q.o.OWNERSHIP,name=assistant,assistant_id=assistant,native_owner='owner',
        owner_pseudonym='opaque-owner',site='university.invalid',state='active',ownership_version=1,
        student_raven_user='student-raven',bot_id=bot,bot_raven_user=bot,parent_channel_id='parent')
    record=NS(doctype=q.o.CONVERSATION,name=conversation,conversation_id=conversation,conversation_version=1,
        ownership_id=assistant,native_owner='owner',site=binding.site,ownership_version=1,state='active',
        parent_channel_id='parent',root_message_id='root',channel_id='thread')
    def channel(name,**changes):
        values=dict(doctype='Raven Channel',name=name,type='Private',is_direct_message=0,is_thread=0,
            is_dm_thread=0,is_ai_thread=0,is_self_message=0,workspace=None,thread_bot=None,
            dm_user_1=None,dm_user_2=None,channel_name=name)
        return NS(**{**values,**changes})
    parent=channel('parent',is_direct_message=1,dm_user_1='student-raven',dm_user_2=bot)
    thread=channel('thread',is_thread=1,is_dm_thread=1,channel_name='root')
    root=NS(doctype='Raven Message',name='root',channel_id='parent',owner='owner',is_thread=1,is_bot_message=0)
    message=NS(doctype='Raven Message',name='private-message',channel_id='thread',owner='owner',is_thread=0,is_bot_message=0)
    native_file=NS(doctype='File',name='private-file',file_name='private.pdf',file_url='/private/files/private.pdf',
        is_private=1,content_hash='digest',attached_to_doctype='Raven Message',attached_to_name=message.name)
    ledger=NS(doctype=files.DOCTYPE,name='file-ledger',native_file=native_file.name,ownership_id=assistant,
        native_owner='owner',ownership_version=1,message_id=message.name,channel_id='thread',content_hash='digest',
        url_digest=files.url_digest(native_file.file_url),state='active')
    native_bot=NS(doctype='Raven Bot',name=bot,bot_name=bot,raven_user=bot,is_ai_bot=0,bot_functions=[],
        openai_assistant_id=None,openai_vector_store_id=None,student_user=None)
    raven=NS(doctype='Raven User',name=bot,type='Bot',bot=bot,enabled=1,user=None)
    docs={(d.doctype,d.name):d for d in [binding,record,parent,thread,root,message,native_file,ledger,native_bot,raven]}
    members=[NS(doctype='Raven Channel Member',name=str(i),channel_id=c,user_id=u)
             for i,(c,u) in enumerate([('parent','student-raven'),('parent',bot),('thread','student-raven'),('thread',bot)])]
    identity=['student-raven']
    site.f.session.user='owner'
    monkeypatch.setattr(q.config,'personal_enabled',lambda:True)
    monkeypatch.setattr(q.o,'session_owner',lambda **kw:('owner',identity[0]))
    monkeypatch.setattr(q.o.policy,'opaque',lambda kind,user:'opaque-'+user)
    monkeypatch.setattr(site.f.db,'escape',lambda value:"'"+value.replace("'","''")+"'",raising=False)
    monkeypatch.setattr(site.f.db,'table_exists',lambda *args,**kw:True,raising=False)
    def current(kind,filters,fieldname,**kw):
        assert kw['for_update'] is True and kw['cache'] is False and kw['as_dict'] is True
        rows=members if kind=='Raven Channel Member' else [doc for (dt,_),doc in docs.items() if dt==kind]
        def matches(doc):
            for key,value in filters.items():
                actual=getattr(doc,key,None)
                if isinstance(value,list):
                    assert value[0]=='in'
                    if actual not in value[1]:return False
                elif actual!=value:return False
            return True
        return [{key:getattr(doc,key,None) for key in fieldname} for doc in rows if matches(doc)][:kw['limit']]
    def get_doc(kind,name,**kw):
        assert kw.get('for_update') is True
        if (kind,name) not in docs:raise site.f.DoesNotExistError()
        return docs[(kind,name)]
    monkeypatch.setattr(site.f.db,'get_values',current)
    monkeypatch.setattr(site.f,'get_doc',get_doc)
    # Fixed synthetic schema, no custom SQL functions or native DB claims.
    def database():
        db=sqlite3.connect(':memory:')
        groups={}
        for (kind,_),doc in docs.items():groups.setdefault(kind,[]).append(vars(doc))
        groups['Raven Channel Member']=[vars(doc) for doc in members]
        groups['Raven Mention']=[{'name':'mention-private','parent':'private-message'},{'name':'mention-ordinary','parent':'ordinary-message'}]
        groups['Raven Message'].append({'name':'ordinary-message','channel_id':'ordinary','owner':'teacher','is_thread':0,'is_bot_message':0})
        groups['Raven Message'].append({'name':'foreign-message','channel_id':'foreign-parent','owner':'foreign','is_thread':0,'is_bot_message':0})
        groups['Raven Channel'].append(vars(channel('ordinary',type='Public')))
        groups['Raven Channel'].append(vars(channel('foreign-parent',is_direct_message=1)))
        groups['File'].append({'name':'ordinary-file','file_name':'ordinary.pdf','file_url':'/files/ordinary.pdf','is_private':0,'content_hash':'ordinary','attached_to_doctype':None,'attached_to_name':None})
        foreign={**vars(binding),'name':'foreign-binding','assistant_id':'foreign-binding','native_owner':'foreign','parent_channel_id':'foreign-parent','bot_id':'foreign-bot','bot_raven_user':'foreign-bot'}
        groups[q.o.OWNERSHIP].append(foreign)
        for kind,rows in groups.items():
            columns=sorted({key for row in rows for key,value in row.items() if key!='doctype' and not isinstance(value,(list,dict))})
            db.execute('CREATE TABLE `tab'+kind+'` ('+','.join('`'+key+'`' for key in columns)+')')
            for row in rows:
                db.execute('INSERT INTO `tab'+kind+'` VALUES ('+','.join('?' for _ in columns)+')',[row.get(key) for key in columns])
        return db
    def selected(kind):
        db=database()
        try:
            predicate=q.native_condition(kind)
            result=db.execute('SELECT name FROM `tab'+kind+'` WHERE '+predicate+' ORDER BY name LIMIT 100').fetchall()
            count=db.execute('SELECT COUNT(*) FROM `tab'+kind+'` WHERE '+predicate).fetchone()[0]
            assert count==len(result)
            return [row[0] for row in result]
        finally:db.close()
    return NS(q=q,files=files,subjects=subjects,binding=binding,record=record,parent=parent,thread=thread,
        root=root,message=message,native_file=native_file,ledger=ledger,native_bot=native_bot,raven=raven,
        docs=docs,members=members,identity=identity,selected=selected,database=database)


@pytest.mark.parametrize('change',['identity','version','site','pair','retired','pseudonym'])
def test_typed_binding_barrier_matches_direct_denial_and_keeps_ordinary(authority_fixture,change):
    f=authority_fixture
    if change=='identity':f.identity[0]='new-raven-identity'
    elif change=='version':f.binding.ownership_version=2
    elif change=='site':f.binding.site='wrong.invalid'
    elif change=='pair':f.raven.bot='foreign-bot'
    elif change=='retired':f.binding.state='retired'
    elif change=='pseudonym':f.binding.owner_pseudonym='foreign'
    with pytest.raises(PermissionError):f.q.o.current()
    assert f.q.authority() is None
    assert f.selected('Raven Message')==['ordinary-message']
    assert f.selected('File')==['ordinary-file']
    assert f.selected('Raven Mention')==['mention-ordinary']


@pytest.mark.parametrize('change',['retired','version','site','parent','root_owner','thread_ai','third_member'])
def test_conversation_denied_file_and_saved_mention_lists_match_direct(authority_fixture,change):
    f=authority_fixture
    if change=='retired':f.record.state='retired'
    elif change=='version':f.record.ownership_version=2
    elif change=='site':f.record.site='wrong.invalid'
    elif change=='parent':f.record.parent_channel_id='ordinary'
    elif change=='root_owner':f.root.owner='foreign'
    elif change=='thread_ai':f.thread.is_ai_thread=1
    else:f.members.append(type(f.members[0])(doctype='Raven Channel Member',name='third',channel_id='thread',user_id='third'))
    with pytest.raises(PermissionError):f.subjects.require('Raven Message','private-message')
    with pytest.raises(PermissionError):f.files.checked(f.ledger)
    assert f.selected('File')==['ordinary-file']
    assert 'private-message' not in f.selected('Raven Message')
    assert f.selected('Raven Mention')==['mention-ordinary']
    assert 'ordinary-message' in f.selected('Raven Message')


@pytest.mark.parametrize('field,value',[('state','retired'),('ownership_version',2),('native_owner','foreign'),('channel_id','ordinary'),('message_id','ordinary-message')])
def test_file_relational_linkage_and_version_precede_filename_url_count(authority_fixture,field,value):
    f=authority_fixture;setattr(f.ledger,field,value)
    assert f.selected('File')==['ordinary-file']


def test_valid_owner_private_rows_and_ordinary_rows_are_available_foreign_hidden(authority_fixture):
    f=authority_fixture
    assert f.q.o.current() is f.binding
    assert f.files.checked(f.ledger) is f.binding
    assert f.selected('File')==['ordinary-file','private-file']
    assert f.selected('Raven Message')==['ordinary-message','private-message','root']
    assert f.selected('Raven Mention')==['mention-ordinary','mention-private']


def test_qb_uses_same_predicate_with_framework_rendered_alias(authority_fixture,monkeypatch):
    """Expression-rendering double only; actual native PyPika/MariaDB remains pending."""
    import sys,types
    f=authority_fixture
    terms=types.ModuleType('pypika.terms');terms.Criterion=type('Criterion',(),{})
    package=types.ModuleType('pypika');package.terms=terms
    monkeypatch.setitem(sys.modules,'pypika',package);monkeypatch.setitem(sys.modules,'pypika.terms',terms)
    class Field:
        def __init__(self,name):self.name=name
        def get_sql(self,**kw):
            assert kw['with_namespace'] is True
            return '`file_alias`.`'+self.name+'`'
    class Table:
        def __getattr__(self,name):return Field(name)
    expression=f.q.criterion('File',Table())
    expected=f.q.condition('File',lambda name:'`file_alias`.`'+name+'`',f.q.authority())
    assert expression.get_sql(quote_char='`')=='('+expected+')'
    f.record.state='retired'
    db=f.database()
    try:
        rows=db.execute('SELECT file_alias.file_name,file_alias.file_url FROM `tabFile` file_alias WHERE '+f.q.criterion('File',Table()).get_sql(quote_char='`')).fetchall()
        assert rows==[('ordinary.pdf','/files/ordinary.pdf')]
    finally:db.close()


def test_absent_own_binding_does_not_block_ordinary_university_rows(authority_fixture):
    f=authority_fixture
    del f.docs[(f.q.o.OWNERSHIP,f.binding.name)]
    assert f.q.authority() is None
    # Re-add the row only in SQL to model stale persisted managed data after the
    # current read denied it. No positive cache or user-chosen binding is used.
    f.docs[(f.q.o.OWNERSHIP,f.binding.name)]=f.binding
    f.binding.state='retired'
    assert f.selected('File')==['ordinary-file']
    assert f.selected('Raven Message')==['ordinary-message']


def test_storage_failure_in_barrier_is_not_an_unmanaged_fallback(authority_fixture,monkeypatch):
    f=authority_fixture
    monkeypatch.setattr(f.q.o,'current',lambda:(_ for _ in ()).throw(RuntimeError()))
    with pytest.raises(RuntimeError):f.q.authority()
