"""In-memory Frappe metadata adapter and disposable bytes, not a Frappe DB."""
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
import frappe
import re
from eye_college import account_deletion_raven_file_context as context
from eye_college import account_deletion_raven_file_worker_context as worker_context
from eye_college import account_deletion_raven_file_plan as plan
from eye_college.account_deletion_raven_file_guard import RavenFileDeletionGuard
from raven_worker_connected_fixture import ConnectedRavenFixture, Row

class FakeFile(RavenFileDeletionGuard):
    def __init__(self, harness, row): self.harness, self.row = harness, row
    def get(self, key): return self.row.get(key)
    def delete_file_data_content(self):
        path=self.harness.site/'private'/'files'/self.row['file_url'].rsplit('/',1)[-1]
        if path.exists(): path.unlink()
    def delete(self, **kwargs):
        self._delete_file_on_disk()
        self.harness.db.rows.pop(('File',self.row['name']))

class CycleFixture:
    def setup_cycle(self):
        ConnectedRavenFixture.setUp(self)
        self.site=Path(self.tmp.name)/'site'; (self.site/'private'/'files').mkdir(parents=True)
        self.path=self.site/'private'/'files'/'target.bin'; self.path.write_bytes(b'private image')
        self.db.rows['Raven Message','q'].update(message_type='Image',message_batch_id=None,
            file='/private/files/target.bin',file_thumbnail=None)
        self.db.rows['File','f'] = Row(name='f',file_url='/private/files/target.bin',thumbnail_url=None,
            is_private=1,content_hash='hash',owner=self.owner,attached_to_doctype='Raven Message',
            attached_to_name='q',attached_to_field='file',creation=datetime(2026,2,1))
        original_sql=self.db.sql
        def sql(query,args,**kwargs):
            if 'information_schema.STATISTICS' in query: return [Row(INDEX_NAME='fixture_index',SUB_PART=None)]
            if '`tabAccount Deletion Raven File Intent`' in query:
                return [v for (dt,_),v in self.db.rows.items() if dt=='Account Deletion Raven File Intent' and v.event_reference==args[0]]
            if '`tabRaven Message`' in query and 'channel_id=%s' in query:
                return [v for (dt,_),v in self.db.rows.items() if dt=='Raven Message' and v.channel_id==args[0]]
            if '`tabFile`' in query and 'attached_to_doctype=%s' in query:
                return [v for (dt,_),v in self.db.rows.items() if dt=='File' and v.attached_to_doctype==args[0] and v.attached_to_name==args[1]]
            if 'LIKE %s' in query:
                table='File' if '`tabFile`' in query else 'Raven Message'
                field=re.search(r'\((\w+)=%s',query).group(1)
                url,own=args[0],args[-1]
                return [Row(name=name,referenced_path=value[field]) for (dt,name),value in self.db.rows.items() if dt==table and name!=own
                        and isinstance(value.get(field),str) and (value[field]==url or value[field].startswith(url+'?') or value[field].startswith(url+'#'))]
            if '`tabFile`' in query and 'WHERE file_url=%s' in query:
                return [v for (dt,_),v in self.db.rows.items() if dt=='File' and v.file_url==args[0]]
            return original_sql(query,args,**kwargs)
        self.db.sql=sql
        def doc(doctype,name=None,**kwargs):
            if isinstance(doctype,dict):
                class Insert:
                    def insert(inner,**kw):
                        key=doctype.get('intent_reference',doctype.get('step_reference',doctype.get('event_reference')))
                        self.db.rows[doctype['doctype'],key]=Row(doctype)
                return Insert()
            if doctype=='File': return FakeFile(self,self.db.rows[doctype,name])
            class Message:
                def delete(inner,**kw): self.db.rows.pop((doctype,name))
            return Message()
        members=lambda _: [Row(user_id=self.owner),Row(user_id='assistant')]
        patches=[patch.object(frappe,'get_doc',doc),patch.object(frappe,'get_site_path',lambda *p: str(self.site.joinpath(*p))),
            patch.object(frappe,'get_hooks',return_value=[]),patch.object(frappe.utils,'get_url',return_value='https://site.example'),
            patch.object(plan,'require_raven_locking_session'),patch.object(context,'require_raven_locking_session'),
            patch.object(context,'lock_channel_members',members),
            patch.object(worker_context,'lock_channel_members',members),
            patch.object(context,'prepare_due_revocation',return_value=self.reference)]
        for item in patches: item.start(); self.addCleanup(item.stop)
