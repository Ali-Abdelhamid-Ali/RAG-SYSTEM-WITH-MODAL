"""Final native principal fence; managed shares never override query conditions."""
import json

import frappe

from . import private_doctypes as doctype_guard,personal_ownership as o,personal_subjects as subjects,personal_queries as queries,personal_native_adapters as adapters,personal_files as files


def docshare_guard(doc,method=None):
    targets=[doc]
    before=doc.get_doc_before_save() if hasattr(doc,'get_doc_before_save') else None
    if before is not None:targets.append(before)
    for target in targets:
        kind=target.get('share_doctype');name=target.get('share_name')
        if kind and name and (doctype_guard.is_private_doctype(kind) or subjects.managed(kind,name)):o.deny()


def activation_preflight():
    """Current typed queries, no cleanup or adoption of conflicting shares."""
    if not adapters.ready():return
    for private in doctype_guard.PRIVATE_DOCTYPES:
        if not frappe.db.table_exists(private,cached=False):continue
        start=None
        while True:
            found=frappe.db.get_values(private,filters={'name':['>',start]} if start else {},fieldname=['name'],as_dict=True,for_update=True,cache=False,limit=100,order_by='name asc')
            subjects.no_shares([(private,row['name']) for row in found])
            if private=='Assistant Personal File':
                for row in found:
                    record=frappe.get_doc(private,row['name'],for_update=True)
                    subjects.no_shares([('File',record.native_file)])
            if len(found)<100:break
            start=found[-1]['name']
    for kind,field in [(o.OWNERSHIP,'name'),(o.OWNERSHIP,'bot_id'),(o.OWNERSHIP,'bot_raven_user'),(o.OWNERSHIP,'parent_channel_id'),
                       (o.CONVERSATION,'name'),(o.CONVERSATION,'channel_id'),(o.CONVERSATION,'root_message_id')]:
        target={o.OWNERSHIP:o.OWNERSHIP,o.CONVERSATION:o.CONVERSATION}.get(kind)
        target={'bot_id':'Raven Bot','bot_raven_user':'Raven User','parent_channel_id':'Raven Channel','channel_id':'Raven Channel','root_message_id':'Raven Message'}.get(field,target)
        start=None
        while True:
            filters={'name':['>',start]} if start else {}
            batch=frappe.db.get_values(kind,filters=filters,fieldname=['name',field] if field!='name' else ['name'],
                as_dict=True,for_update=True,cache=False,limit=100,order_by='name asc')
            subjects.no_shares([(target,row.get(field)) for row in batch])
            if len(batch)<100:break
            start=batch[-1]['name']


def _arguments():
    data=getattr(frappe,'form_dict',{}) or {}
    if not isinstance(data,dict):o.deny()
    return data


def expanded_references(document):
    """Mirror native v1 expansion depth; guard only typed managed references."""
    meta=frappe.get_meta(document.doctype)
    for field in meta.get_link_fields()+meta.get_dynamic_link_fields():
        name=document.get(field.fieldname)
        if not name:continue
        kind=field.options if field.fieldtype=='Link' else document.get(field.options)
        if doctype_guard.is_private_doctype(kind):o.deny()
        if kind in subjects.KINDS:subjects.require(kind,str(name))
    for field in meta.get_table_fields():
        children=document.get(field.fieldname) or []
        for child in children:
            for link in frappe.get_meta(field.options).get_link_fields():
                name=child.get(link.fieldname)
                if not name:continue
                if doctype_guard.is_private_doctype(link.options):o.deny()
                if link.options in subjects.KINDS:subjects.require(link.options,str(name))


def auth_fence():
    """Native auth_hooks runs after OAuth/API-key auth, not before_request."""
    if not adapters.ready():return
    data=_arguments();kind=data.get('doctype') or data.get('dt');name=data.get('name') or data.get('docname') or data.get('dn')
    request=getattr(frappe,'request',None);route_method=None
    if request and getattr(request,'path','').startswith('/api/'):
        from frappe.api import API_URL_MAP
        from werkzeug.exceptions import NotFound,MethodNotAllowed
        try:
            endpoint,args=API_URL_MAP.bind_to_environ(request.environ).match()
        except (NotFound,MethodNotAllowed):args={}
        kind=args.get('doctype',kind);name=args.get('name',name);route_method=args.get('method')
    if isinstance(data.get('doc'),str):
        if len(data['doc'])>1024*1024:o.deny()
        value=json.loads(data['doc']);kind=value.get('doctype',kind);name=value.get('name',name)
    if doctype_guard.is_private_doctype(kind):o.deny()
    if kind in subjects.KINDS:
        frappe.local.personal_protected_response=True
        if data.get('debug') not in (None,False,0,'0','false'):o.deny()
        data['debug']=False
        if not name and data.get('cmd')=='frappe.client.get' and data.get('filters'):
            filters=json.loads(data['filters']) if isinstance(data['filters'],str) else data['filters']
            current=frappe.get_doc(kind,filters,for_update=True)
            name=current.name;data['name']=name;data.pop('filters',None)
        deleting=getattr(request,'method',None)=='DELETE' or data.get('cmd')=='frappe.client.delete'
        if name:subjects.require(kind,str(name),'delete' if deleting else 'read')
    if name and kind and 'expand_links' in data:
        from frappe.utils import sbool
        if sbool(data['expand_links']):expanded_references(subjects.doc(kind,str(name)))
    # Both native v1 and v2 document methods accept in-memory documents.
    document=data.get('document') or data.get('docs')
    if isinstance(document,str):
        if len(document)>1024*1024:o.deny()
        document=json.loads(document)
    method=route_method or data.get('method') or data.get('run_method')
    if isinstance(document,dict):
        kind=document.get('doctype',kind);name=document.get('name',name)
    if kind=='File' and method=='optimize_file':
        if not name:o.deny()
        files.guard_optimization(name)
    command=data.get('cmd','')
    if isinstance(command,str) and command.startswith('raven.api.'):
        for key in ('message_id','linked_message'):
            if data.get(key):subjects.reference('Raven Message',data[key])
    if isinstance(document,dict):
        if doctype_guard.is_private_doctype(document.get('doctype')):o.deny()
        if document.get('doctype') in subjects.KINDS and document.get('name'):
            subjects.require(document['doctype'],document['name'])


def after_request(response=None):
    if response is not None and getattr(frappe.local,'personal_protected_response',False):
        response.headers['Cache-Control']='private, no-store'
    return response


@frappe.whitelist()
def export_query():
    from frappe.desk import reportview
    from frappe.desk.utils import pop_csv_params
    args=reportview.get_form_params()
    if args.doctype not in subjects.KINDS:return reportview.export_query()
    args['limit_page_length']=None;args['as_list']=True
    csv=pop_csv_params(args);background=int(args.pop('export_in_background',0))
    if background:
        email=frappe.get_cached_value('User',frappe.session.user,'email')
        frappe.enqueue('raven_chat_bridge.personal_generic.run_export',user_email=email,form_params=dict(args),csv_params=csv,queue='long',now=frappe.flags.in_test)
        # Preserve native success notification; no data is generated yet.
        frappe.msgprint(frappe._('Your report is being generated in the background. You will receive an email on {0} with a download link once it is ready.').format(email))
        return
    with queries.export_scope():return reportview._export_query(args,csv)


def run_export(user_email,form_params,csv_params):
    from frappe.desk import reportview
    if form_params.get('doctype') not in subjects.KINDS:o.deny()
    # Worker identity is established by native job execution, never set here.
    with queries.export_scope():return reportview.run_report_view_export_job(user_email,frappe._dict(form_params),csv_params)
