"""Static profile census only: never imports Frappe, native controllers or product."""
import ast
import json
from pathlib import Path

BASE=Path(__file__).resolve().parents[1]
SOURCE=BASE/'raven_chat_bridge'
A0='assistant-v2/a0'
FULL='assistant-full-r1/personal-native'
AUTH='assistant-full-r1/auth-native'
AUTH_NAMES=frozenset({'full_browser.bootstrap','full_browser.renew','full_browser.logout'})
AUTH_DOCTYPES=frozenset({'Assistant Full Session','Assistant Full Auth Grant','Assistant Full Auth Event'})
A0_NAMES=frozenset({'commissioning.linkage_status','commissioning.acceptance_chain',
    'commissioning.acceptance_revocation_state','library_actions.library_tree',
    'library_actions.save_library_selection','lms_entry.open_assistant','vault.view_answer'})
FULL_NAMES=frozenset({'personal_entry.open_assistant','personal_entry.new_conversation',
    'personal_entry.list_conversations','personal_native_adapters.get_user_list',
    'personal_native_adapters.get_all_channels','personal_native_adapters.get_channels',
    'personal_native_adapters.create_direct_message_channel'})
ALIASES={
    'raven.api.raven_users.get_list':'raven_chat_bridge.personal_native_adapters.get_user_list',
    'raven.api.raven_channel.get_all_channels':'raven_chat_bridge.personal_native_adapters.get_all_channels',
    'raven.api.raven_channel.get_channels':'raven_chat_bridge.personal_native_adapters.get_channels',
    'raven.api.raven_channel.create_direct_message_channel':'raven_chat_bridge.personal_native_adapters.create_direct_message_channel'}
A0_DOCTYPES=frozenset({'Assistant Outbox','Assistant Inbox Receipt','Assistant Policy Lock','Assistant Answer Vault','Assistant Tombstone'})
FULL_DOCTYPES=frozenset({'Assistant Personal Ownership','Assistant Personal Conversation'})


def contract():return json.loads((BASE/'endpoint_contracts.json').read_text())


def retired():
    candidates=[BASE.parent/'contracts/assistant_v2/retired_routes.json',BASE/'contracts/assistant_v2/retired_routes.json']
    return json.loads(next(path for path in candidates if path.is_file()).read_text())['exposures']


def validate_profiles(metadata=None,baseline=None):
    metadata=contract() if metadata is None else metadata
    baseline=retired() if baseline is None else baseline
    records=metadata['endpoints'];declared={row['endpoint']:row for row in records}
    assert len(declared)==len(records)==metadata['endpoint_count']==17
    assert all(row['profile'] in {A0,FULL,AUTH} and row['allow_guest'] is False for row in records)
    for profile,names in ((A0,A0_NAMES),(FULL,FULL_NAMES),(AUTH,AUTH_NAMES)):
        assert {row['endpoint'] for row in records if row['profile']==profile}=={'raven_chat_bridge.'+name for name in names}
    kept={r['route'] for r in baseline if r['method']=='RPC' and r['status']=='kept'}
    assert kept=={'raven_chat_bridge.'+name for name in A0_NAMES}
    alias_rows=metadata['native_aliases']
    assert len(alias_rows)==4 and all(row['profile']==FULL for row in alias_rows)
    assert {row['route']:row['target'] for row in alias_rows}==ALIASES
    assert all(row['target'] in declared and declared[row['target']]['profile']==FULL for row in alias_rows)
    # These exact native routes were removed from A0 and are separately bound
    # to new Full managed-only wrappers; the old A0 disposition stays frozen.
    for route in ALIASES:
        old=[r for r in baseline if r['method']=='RPC-ALIAS' and r['route']==route]
        assert len(old)==1 and old[0]['status']=='removed'
    assert set(metadata['doctype_profiles'])=={A0,FULL,AUTH}
    assert set(metadata['doctype_profiles'][A0])==A0_DOCTYPES and len(metadata['doctype_profiles'][A0])==5
    assert set(metadata['doctype_profiles'][FULL])==FULL_DOCTYPES and len(metadata['doctype_profiles'][FULL])==2
    assert set(metadata['doctype_profiles'][AUTH])==AUTH_DOCTYPES and len(metadata['doctype_profiles'][AUTH])==3
    return declared


def declared_full_rpcs():
    validate_profiles()
    return set(FULL_NAMES | AUTH_NAMES)


def runtime_signatures():
    actual={}
    for path in SOURCE.rglob('*.py'):
        for node in ast.walk(ast.parse(path.read_text())):
            if not isinstance(node,(ast.FunctionDef,ast.AsyncFunctionDef)):continue
            deco=next((d for d in node.decorator_list if isinstance(d,ast.Call) and ast.unparse(d.func)=='frappe.whitelist'),None)
            if deco is None:continue
            name='raven_chat_bridge.'+path.stem+'.'+node.name
            assert name not in actual
            options={item.arg:ast.literal_eval(item.value) for item in deco.keywords}
            actual[name]=(ast.unparse(node.args),options.get('methods',[]),options.get('allow_guest',False),ast.unparse(node.returns) if node.returns else None)
    return actual


def assert_runtime_surface(metadata=None):
    declared=validate_profiles(metadata)
    assert runtime_signatures()=={name:(row['input_signature'],row['http_methods'],row['allow_guest'],row['output_type']) for name,row in declared.items()}
    tree=ast.parse((SOURCE/'hooks.py').read_text())
    actual=next(ast.literal_eval(n.value) for n in tree.body if isinstance(n,ast.Assign) and any(isinstance(t,ast.Name) and t.id=='override_whitelisted_methods' for t in n.targets))
    assert actual==ALIASES


def assert_classified(exposures,baseline=None,metadata=None):
    baseline=retired() if baseline is None else baseline
    declared=validate_profiles(metadata,baseline)
    metadata=contract() if metadata is None else metadata
    old={(r['source'],r['method'],r['route']):r for r in baseline}
    assert len(old)==len(baseline)
    full={( 'bridge/'+row['source'],'RPC',name) for name,row in declared.items() if row['profile'] in {FULL,AUTH}}
    aliases={('bridge/raven_chat_bridge/hooks.py','RPC-ALIAS',row['route']) for row in metadata['native_aliases']}
    actual=[]
    for exposure in exposures:
        key=(exposure['source'],exposure['method'],exposure['route']);actual.append(key)
        if key in full or key in aliases:continue
        assert key in old,('Unclassified surface',key)
        # Removed legacy RPCs and aliases must stay absent; only the exact
        # separately declared Full aliases above may reuse native route names.
        if exposure['method'] in {'RPC','RPC-ALIAS'}:
            assert old[key]['status']=='kept',('Resurrected legacy surface',key)
    assert len(actual)==len(set(actual))
    assert full|aliases<=set(actual)
