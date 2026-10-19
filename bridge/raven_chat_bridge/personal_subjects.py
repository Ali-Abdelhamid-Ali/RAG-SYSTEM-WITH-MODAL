"""Current typed subjects; unknown state never becomes an unmanaged grant."""
import frappe

from . import private_doctypes as doctype_guard,personal_ownership as o,personal_visibility as v,personal_native_adapters as adapters

REFERENCES={'Raven Mention':('Raven Message','parent'),'Raven Message Links':('Raven Message','parent'),'Raven Pinned Messages':('Raven Message','message_id'),'Raven Message Reaction':('Raven Message','message')}
KINDS=doctype_guard.NATIVE_PERSONAL_DOCTYPES|{'File'}|set(REFERENCES)


def doc(kind,name):
    if not isinstance(name,str) or not name or len(name)>140:o.deny()
    return frappe.get_doc(kind,name,for_update=True)


def managed(kind,name):
    if doctype_guard.is_private_doctype(kind):return True
    if kind in REFERENCES:
        current=doc(kind,name);target,field=REFERENCES[kind]
        return managed(target,current.get(field))
    if kind=='File':
        if not frappe.db.table_exists('Assistant Personal File',cached=False):return False
        return bool(o.current_rows('Assistant Personal File',{'native_file':name},['name'],2))
    return kind in v.KINDS and bool(v.graph(doc(kind,name))[0])


def require(kind,name,ptype='read'):
    if doctype_guard.is_private_doctype(kind):o.deny()
    if kind in REFERENCES:
        current=doc(kind,name);target,field=REFERENCES[kind]
        require(target,current.get(field),ptype)
        return current
    if kind=='File':
        # File controller's mixin is the authority for aliases and provenance.
        current=doc(kind,name)
        if managed(kind,name):current.check_personal_access()
        return current
    current=doc(kind,name)
    if kind in v.KINDS:v.guard_document(current,ptype=ptype)
    return current


def no_shares(targets):
    """Current targeted locks, including absent-row ranges; rehearsal proves races."""
    for kind,name in sorted(set(targets)):
        if not name:continue
        if o.current_rows('DocShare',{'share_doctype':kind,'share_name':name},['name'],1):o.deny()


def ownership_targets(binding):
    return [(o.OWNERSHIP,binding.name),('Raven Bot',binding.bot_id),
            ('Raven User',binding.bot_raven_user),('Raven Channel',getattr(binding,'parent_channel_id',None))]


def conversation_targets(record):
    return [(o.CONVERSATION,record.name),('Raven Message',record.root_message_id),('Raven Channel',record.channel_id)]


def reference(kind,name,channel=None):
    if not managed(kind,name):return
    current=require(kind,name)
    if channel is not None and getattr(current,'channel_id',None)!=channel:o.deny()


def native_query_condition(kind):
    """SQL condition from the exact managed-only hook, never client SQL."""
    return adapters._query(kind)


def guard_reference_document(current):
    kind=current.doctype
    if kind not in REFERENCES:return
    target,field=REFERENCES[kind]
    before=current.get_doc_before_save() if hasattr(current,'get_doc_before_save') else None
    identifiers={current.get(field)}
    if before is not None:identifiers.add(before.get(field))
    for identifier in identifiers:
        if identifier:reference(target,identifier)
    if before and any(managed(target,identifier) for identifier in identifiers if identifier) and before.get(field)!=current.get(field):o.deny()
