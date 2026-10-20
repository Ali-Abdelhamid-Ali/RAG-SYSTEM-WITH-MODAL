"""Exact File RPC admission; native serialization/ZIP implementation is retained."""
import json

import frappe
from frappe.core.doctype.file.file import File

from . import personal_files as files,personal_subjects as subjects,personal_ownership as o


@frappe.whitelist(methods=['POST'])
def unzip_file(name:str):
    from frappe.core.api.file import unzip_file as native
    subjects.require('File',name)
    if files.provenance(name) is not None:o.deny()
    return native(name=name)


@frappe.whitelist()
def get_attached_images(doctype:str,names:list[str]|str)->frappe._dict:
    from frappe.core.api.file import get_attached_images as native
    identifiers=json.loads(names) if isinstance(names,str) else names
    if not isinstance(identifiers,list):o.deny()
    if doctype in subjects.KINDS:
        for identifier in identifiers:subjects.require(doctype,identifier)
    return native(doctype=doctype,names=names)


@frappe.whitelist()
def get_files_in_folder(folder:str,start:int=0,page_length:int=20)->dict:
    from frappe.core.api.file import get_files_in_folder as native
    return native(folder=folder,start=start,page_length=page_length)


@frappe.whitelist()
def get_files_by_search_text(text:str)->list[dict]:
    from frappe.core.api.file import get_files_by_search_text as native
    return native(text=text)


@frappe.whitelist()
def move_file(file_list:list[File|dict]|str,new_parent:str,old_parent:str)->None:
    from frappe.core.api.file import move_file as native
    items=json.loads(file_list) if isinstance(file_list,str) else file_list
    if not isinstance(items,list):o.deny()
    for item in items:
        subjects.require('File',item.get('name'))
        if files.provenance(item.get('name')) is not None:o.deny()
    return native(file_list=file_list,new_parent=new_parent,old_parent=old_parent)


@frappe.whitelist()
def zip_files(files:str):
    from frappe.core.api.file import zip_files as native
    identifiers=json.loads(files)
    if not isinstance(identifiers,list):o.deny()
    for identifier in identifiers:subjects.require('File',identifier)
    return native(files=files)


@frappe.whitelist()
def download_file(file_url):
    from frappe.handler import download_file as native
    # is_downloadable examines each logical candidate; foreign=False must not
    # abort lookup before an independently uploaded own candidate is examined.
    return native(file_url=file_url)


@frappe.whitelist()
def get_preview_link(urls:list[str]|str):
    from raven.api.preview_links import get_preview_link as native
    identifiers=json.loads(urls) if isinstance(urls,str) else urls
    for url in identifiers:
        if files.url_rows(url):o.deny()
    return native(urls=urls)


@frappe.whitelist()
def get_previews(urls:list[str]|str):
    from raven.api.preview_links import get_previews as native
    identifiers=json.loads(urls) if isinstance(urls,str) else urls
    for url in identifiers:
        if files.url_rows(url):o.deny()
    return native(urls=urls)
