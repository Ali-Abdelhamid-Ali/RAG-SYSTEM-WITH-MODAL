"""Extend the connected Frappe stand-in with local profile/history operations."""
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import patch
import frappe
from eye_college import account_deletion_local_preparation as local_job
from eye_college import account_deletion_local_identity as local_identity
from eye_college import account_deletion_profile_files as profile_files
from eye_college import assistant_history_cleanup as history
from eye_college.tests.test_account_deletion_raven_delete_pure import Row


def setup_local_preparation(harness):
    frappe.local.cache = {}
    creation = datetime(2026, 1, 1)
    now = datetime(2026, 2, 1)
    confirmation = harness.db.rows['Account Deletion Confirmation','req']
    confirmation.update(request_reference='req', confirmed_at=creation, processing_days=30,
                        deletion_due_at=datetime(2026,1,31), approved_user=harness.owner,
                        retained_user_name='retired-'+'a'*32+'@account.invalid')
    harness.db.rows['User',harness.owner] = Row(name=harness.owner, creation=creation, enabled=0,
        user_image=None, banner_image=None, email=harness.owner, full_name='Student')
    harness.db.table_exists = lambda doctype: False
    harness.db.set_value = lambda doctype, name, values, **kw: harness.db.rows[doctype,name].update(values)
    harness.db.delete = lambda *args, **kwargs: None
    sql = harness.db.sql
    def execute(query, args, **kwargs):
        if '`tabGrounded Assistant Turn`' in query or '`__Auth`' in query:
            return []
        if '`tabAccount Deletion Photo Manifest`' in query:
            return [Row(name=name, file_id=row.get('file_id')) for (dt,name),row in harness.db.rows.items()
                    if dt=='Account Deletion Photo Manifest' and row.get('request_reference')==args[0]]
        return sql(query,args,**kwargs)
    harness.db.sql = execute
    cache = SimpleNamespace(make_key=lambda key:key.encode(), scan_iter=lambda **kw: iter(()))
    issue = Row(raised_by=harness.owner, issue_type='Account Deletion')
    patches = [patch.object(local_job,'prepare_due_revocation',return_value=harness.reference),
        patch.object(local_identity,'load_deletion_issue',return_value=(issue,True)),
        patch.object(local_identity,'is_open_deletion_issue',return_value=True),
        patch.object(profile_files,'load_deletion_issue',return_value=(issue,True)),
        patch.object(profile_files,'is_open_deletion_issue',return_value=True),
        patch.object(local_identity,'now_datetime',return_value=now),
        patch.object(profile_files,'now_datetime',return_value=now),
        patch.object(local_identity,'delete_user_sessions'),
        patch.object(history,'cache',return_value=cache)]
    for item in patches: item.start(); harness.addCleanup(item.stop)
    return local_job
