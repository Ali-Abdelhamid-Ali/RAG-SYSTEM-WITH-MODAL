"""Extend the isolated Frappe stand-in with one closed private thread."""
from datetime import datetime
from unittest.mock import patch
import frappe
from eye_college import account_deletion_raven_local_scope as scope
from eye_college import account_deletion_raven_local_delete as deletion
from eye_college import account_deletion_raven_file_plan as plan
from eye_college.tests.test_account_deletion_raven_delete_pure import Row


def setup_local_inbox(harness):
    db, owner, stamp = harness.db, harness.owner, datetime(2026,2,1)
    db.rows['Raven Channel','dm'].update(creation=stamp)
    db.rows['Raven Channel','root'].update(creation=stamp)
    db.rows['Raven Message','root'].update(owner=owner,creation=stamp)
    db.rows['Raven Message','reply'].update(creation=stamp)
    db.rows['Raven Message','system'] = Row(name='system',channel_id='root',owner=owner,creation=stamp,
        message_type='System',is_thread=0,json='{"event":"thread_created","user":"'+owner+'"}')
    original_sql=db.sql
    def sql(query,args=(),**kwargs):
        for table,field in (('Raven Message Reaction','message'),('Raven Reminder','message'),('Raven Scheduled Message','sent_message')):
            if '`tab'+table+'`' in query:
                return [row for (dt,_),row in db.rows.items() if dt==table and row.get(field)==args[0]]
        if 'unique_dm_channel' in query:
            return [Row(name='dm')] if set(args)=={owner,'assistant'} and args[0]==owner else []
        if '`tabRaven Channel Member`' in query:
            return [Row(name='member-'+v,user_id=v,creation=stamp) for v in (owner,'assistant')]
        if '`tabRaven Message`' in query and ('WHERE channel_id=%s' in query or 'WHERE channel_id = %s' in query):
            return [row for (dt,_),row in db.rows.items() if dt=='Raven Message' and row.get('channel_id')==args[0]]
        return original_sql(query,args,**kwargs)
    db.sql=sql
    original_doc=frappe.get_doc
    def doc(doctype,name=None,**kwargs):
        result=original_doc(doctype,name,**kwargs)
        if doctype=='Raven Message' and name=='root':
            delete=result.delete
            def cascade(**kw):
                assert not any(dt=='Raven Message' and row.get('channel_id')=='root' for (dt,_),row in db.rows.items())
                delete(**kw); db.rows.pop(('Raven Channel','root'))
            result.delete=cascade
        return result
    for item in (patch.object(frappe,'get_doc',doc),patch.object(scope,'lock_scheduled_messages',return_value=[]),
                 patch.object(deletion,'lock_scheduled_messages',return_value=[]),
                 patch.object(plan,'_profile_references',return_value=[])):
        item.start(); harness.addCleanup(item.stop)
