"""Native SQLite index is evidence, never current ownership authority."""
import json

import frappe
from raven.api.search import RavenSearch

from . import personal_subjects as subjects,personal_ownership as o


class BridgePersonalRavenSearch(RavenSearch):
    def get_search_filters(self):
        filters=super().get_search_filters()
        allowed=[]
        for identifier in filters.get('parent_channel_id',[]):
            try:subjects.require('Raven Channel',identifier)
            except (frappe.PermissionError,frappe.DoesNotExistError):continue
            allowed.append(identifier)
        return {**filters,'parent_channel_id':allowed}

    def _process_search_results(self,raw_results,query):
        permitted=[]
        for row in raw_results:
            identifier=row['doc_id']
            if not isinstance(identifier,str) or not identifier.startswith('Raven Message:'):o.deny()
            identifier=identifier.removeprefix('Raven Message:')
            try:subjects.require('Raven Message',identifier)
            except (frappe.PermissionError,frappe.DoesNotExistError):continue
            permitted.append(row)
        return super()._process_search_results(permitted,query)


@frappe.whitelist()
def sqlite_search(query:str|None=None,filters:str|None=None,limit:int=20):
    parsed=json.loads(filters) if filters else {}
    if parsed.pop('saved',None):parsed['liked_by']=['LIKE',f'"{frappe.session.user}"']
    if parsed.pop('mentions_me',None):parsed['mentions']=['LIKE',f'|{frappe.session.user}|']
    search=BridgePersonalRavenSearch()
    result=search.get_list(filters=parsed,limit=limit) if not query else search.search(query,filters=parsed)['results']
    return result[:int(limit)]


def _filter(doctype,result):
    if doctype not in subjects.KINDS:return result
    if not isinstance(result,list):o.deny()
    permitted=[]
    for row in result:
        identifier=row.get('name') if isinstance(row,dict) else row[0] if isinstance(row,(list,tuple)) and row else None
        if not isinstance(identifier,str):o.deny()
        try:subjects.require(doctype,identifier)
        except (frappe.PermissionError,frappe.DoesNotExistError):continue
        permitted.append(row)
    frappe.local.personal_protected_response=True
    return permitted


@frappe.whitelist()
def search_widget(doctype:str,txt:str,query:str|None=None,searchfield:str|None=None,start:int=0,page_length:int=10,filters:str|None|dict|list=None,filter_fields:str|None=None,as_dict:bool=False,reference_doctype:str|None=None,ignore_user_permissions:bool=False,*,link_fieldname:str|None=None,for_link_validation:bool=False,query_filters_as_dict:bool=False):
    from frappe.desk.search import search_widget as native
    result=native(doctype,txt,query,searchfield,start,page_length,filters,filter_fields,as_dict,reference_doctype,ignore_user_permissions,link_fieldname=link_fieldname,for_link_validation=for_link_validation,query_filters_as_dict=query_filters_as_dict)
    return _filter(doctype,result)


@frappe.whitelist()
def search_link(doctype:str,txt:str,query:str|None=None,filters:str|dict|list|None=None,page_length:int=10,searchfield:str|None=None,reference_doctype:str|None=None,ignore_user_permissions:bool=False,*,link_fieldname:str|None=None):
    from frappe.desk.search import search_link as native,search_widget as widget,build_for_autosuggest
    if doctype not in subjects.KINDS:return native(doctype,txt,query,filters,page_length,searchfield,reference_doctype,ignore_user_permissions,link_fieldname=link_fieldname)
    result=widget(doctype,txt,query,searchfield,0,page_length,filters,reference_doctype=reference_doctype,ignore_user_permissions=ignore_user_permissions,link_fieldname=link_fieldname)
    return build_for_autosuggest(_filter(doctype,result),doctype=doctype)


@frappe.whitelist()
def validate_link_and_fetch(doctype:str,docname:str|int,fields_to_fetch:list[str]|str|None=None,query:str|None=None,filters:dict|list|str|None=None,**search_args):
    from frappe.client import validate_link_and_fetch as native
    if doctype in subjects.KINDS:subjects.require(doctype,str(docname))
    return native(doctype,docname,fields_to_fetch,query,filters,**search_args)
