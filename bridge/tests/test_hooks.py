"""Tiny native hooks and dedicated queue/watchdog registration contracts."""
import ast
import runpy
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1] / 'raven_chat_bridge'


def test_exact_spa_loader_without_raven_class_rpc_overrides():
    hooks = runpy.run_path(str(ROOT / 'hooks.py'))
    registry=json.loads((ROOT.parent/'endpoint_contracts.json').read_text())
    assert hooks['after_request']==registry['native_after_request']
    assert hooks['auth_hooks']==registry['native_auth_hooks']
    assert hooks['extend_doctype_class']==registry['native_extensions']
    assert hooks['override_whitelisted_methods']=={row['route']:row['target'] for row in registry['native_aliases']}
    assert not hooks.get('override_doctype_class')
    assert not hooks.get('web_include_js')
    assert hooks['scheduler_events'] == {'cron': {'* * * * *': ['raven_chat_bridge.control.tick', 'raven_chat_bridge.full_control.tick', 'raven_chat_bridge.full_academic_outbox.tick', 'raven_chat_bridge.full_academic_sync.tick']}}


def test_tiny_raven_hooks_have_no_network_enqueue_or_provisioning():
    hooks = runpy.run_path(str(ROOT / 'hooks.py'))
    messages=hooks['doc_events']['Raven Message']
    assert messages['after_insert']=='raven_chat_bridge.events.enqueue_student_message'
    assert messages['on_update']=='raven_chat_bridge.events.enqueue_edited_student_message'
    for event in ('before_insert','before_save'):
        assert messages[event]==['raven_chat_bridge.personal_native_adapters.doc_event','raven_chat_bridge.raven_message_guard.validate_message']
    source = (ROOT / 'events.py').read_text()
    assert 'frappe.enqueue' not in source and 'requests' not in source and 'ensure_assistant(' not in source
    assert 'commit(' not in source and 'close(' not in source
    notify = (ROOT / 'lms_sync_notify.py').read_text()
    assert 'frappe.enqueue' not in notify and 'requests' not in notify


def test_all_hook_targets_exist_and_native_policy_mutations_are_covered():
    hooks = runpy.run_path(str(ROOT / 'hooks.py'))
    targets = [hooks[k] for k in ('before_install', 'after_install', 'after_migrate', 'before_uninstall')]
    for mapping in hooks['doc_events'].values():
        for value in mapping.values(): targets.extend(value if isinstance(value, list) else [value])
    for target in targets:
        module, name = target.rsplit('.', 1)
        tree = ast.parse((ROOT / (module.split('.')[-1] + '.py')).read_text())
        assert name in {n.name for n in tree.body if isinstance(n, ast.FunctionDef)}
    for doctype in ('LMS Enrollment', 'LMS Course Progress', 'Has Role', 'User', 'Role', 'Course Lesson', 'Lesson Reference', 'Chapter Reference', 'File'):
        assert 'raven_chat_bridge.policy.mutation' in hooks['doc_events'][doctype]['before_save']
        assert 'raven_chat_bridge.policy.mutation' in hooks['doc_events'][doctype]['on_trash']


def test_python_314_has_no_removed_stdlib_or_deprecated_aio_loop_policy():
    removed = {'cgi', 'cgitb', 'imghdr', 'sndhdr', 'distutils', 'aifc', 'audioop', 'asyncore', 'asynchat', 'telnetlib', 'crypt', 'msilib', 'nis', 'pipes', 'smtpd', 'sunau', 'uu', 'xdrlib', 'lib2to3'}
    for path in ROOT.rglob('*.py'):
        tree = ast.parse(path.read_text(), feature_version=(3, 12))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import): assert not {n.name.split('.')[0] for n in node.names} & removed
            elif isinstance(node, ast.ImportFrom): assert (node.module or '').split('.')[0] not in removed


def test_native_adapter_private_ledgers_have_exact_generic_denial_hooks():
    hooks=runpy.run_path(str(ROOT/'hooks.py'))
    for name in ('Assistant Full Turn','Assistant Full Decision','Assistant Full Private Resource','Assistant Full Academic Dirty'):
        assert hooks['has_permission'][name]=='raven_chat_bridge.doctype_guard.permission'
        assert hooks['permission_query_conditions'][name]=='raven_chat_bridge.doctype_guard.query_conditions'
    tree=ast.parse((ROOT/'full_academic_sync.py').read_text())
    notify=next(node for node in tree.body if isinstance(node,ast.FunctionDef) and node.name=='notify')
    calls={node.func.attr for node in ast.walk(notify) if isinstance(node,ast.Call) and isinstance(node.func,ast.Attribute)}
    assert not calls & {'commit','close','exchange','read_pdf','read_lesson','publish','withdraw','put_part'}
