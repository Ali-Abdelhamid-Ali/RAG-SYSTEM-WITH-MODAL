"""Tiny native hooks and dedicated queue/watchdog registration contracts."""
import ast
import runpy
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1] / 'raven_chat_bridge'


def test_no_after_request_or_raven_class_rpc_overrides():
    hooks = runpy.run_path(str(ROOT / 'hooks.py'))
    assert 'after_request' not in hooks
    assert 'extend_doctype_class' not in hooks
    assert not hooks.get('override_whitelisted_methods')
    assert hooks['web_include_js'] == ['/assets/raven_chat_bridge/js/assistant.js']
    assert hooks['scheduler_events'] == {'cron': {'* * * * *': ['raven_chat_bridge.control.tick']}}


def test_tiny_raven_hooks_have_no_network_enqueue_or_provisioning():
    hooks = runpy.run_path(str(ROOT / 'hooks.py'))
    assert hooks['doc_events']['Raven Message'] == {'before_insert': ['raven_chat_bridge.raven_message_guard.validate_message',
            'raven_chat_bridge.ui_actions.validate_creation_metadata'],
        'before_save': ['raven_chat_bridge.raven_message_guard.validate_message',
            'raven_chat_bridge.ui_actions.validate_creation_metadata'], 'after_insert': 'raven_chat_bridge.events.enqueue_student_message',
        'on_update': 'raven_chat_bridge.events.enqueue_edited_student_message'}
    tree = ast.parse((ROOT / 'events.py').read_text())
    producer = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == '_hook')
    source = ast.unparse(producer)
    assert 'frappe.enqueue' not in source and 'requests' not in source and 'ensure_assistant(' not in source
    assert 'commit(' not in source and 'close(' not in source
    assert hooks['doc_events']['Assistant Outbox'] == {'after_insert': 'raven_chat_bridge.events.control_created'}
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
    for doctype in ('LMS Enrollment', 'LMS Course Progress', 'Has Role', 'User', 'Role', 'Course', 'Course Lesson', 'Lesson Reference', 'Chapter Reference', 'File'):
        assert 'raven_chat_bridge.policy.mutation' in hooks['doc_events'][doctype]['before_save']
        assert 'raven_chat_bridge.policy.mutation' in hooks['doc_events'][doctype]['on_trash']
    for event in ('after_insert', 'on_update', 'on_trash'):
        assert 'raven_chat_bridge.lms_sync_notify.enqueue_lms_content_notice' in hooks['doc_events']['Course'][event]


def test_python_314_has_no_removed_stdlib_or_deprecated_aio_loop_policy():
    removed = {'cgi', 'cgitb', 'imghdr', 'sndhdr', 'distutils', 'aifc', 'audioop', 'asyncore', 'asynchat', 'telnetlib', 'crypt', 'msilib', 'nis', 'pipes', 'smtpd', 'sunau', 'uu', 'xdrlib', 'lib2to3'}
    for path in ROOT.rglob('*.py'):
        tree = ast.parse(path.read_text(), feature_version=(3, 12))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import): assert not {n.name.split('.')[0] for n in node.names} & removed
            elif isinstance(node, ast.ImportFrom): assert (node.module or '').split('.')[0] not in removed
