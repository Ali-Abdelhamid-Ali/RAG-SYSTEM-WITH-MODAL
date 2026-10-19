"""Inactive C3 native binding core. No role grants, session switches or RPCs."""
import uuid

import frappe

from . import config, policy, provisioning, storage, personal_conversations as conversations, personal_lifecycle as lifecycle, personal_factories as factories

OWNERSHIP = 'Assistant Personal Ownership'
CONVERSATION = 'Assistant Personal Conversation'
VERSION = 1


def deny():
    raise frappe.PermissionError('Personal assistant unavailable')


def identifier(value):
    if not isinstance(value, str):
        deny()
    try:
        parsed = uuid.UUID(value)
    except ValueError:
        deny()
    if str(parsed) != value or parsed.version != 4:
        deny()
    return value


def session_owner(*, mutation=False):
    user = getattr(frappe.session, 'user', None)
    if not isinstance(user,str) or not user or user in {'Guest','Administrator'}:
        deny()
    config.personal_principal(user)
    accounts=current_rows('User',{'name':user},['enabled','user_type'],2)
    if len(accounts)!=1 or accounts[0]['enabled']!=1 or accounts[0]['user_type']!='Website User':
        deny()
    roles=current_rows('Has Role',{'parent':user,'parenttype':'User','parentfield':'roles'},['role'],101)
    names={row['role'] for row in roles}
    if (len(roles)>=101 or not names.intersection(provisioning.configured_student_roles())
            or names.intersection(provisioning.PRIVILEGED_ROLES)):
        deny()
    if provisioning.student_record_required():
        if not current_rows('Student',{'user':user},['name'],2):
            deny()
    if mutation and getattr(getattr(frappe.local, 'request', None), 'method', None) != 'POST':
        deny()
    rows = current_rows('Raven User',{'user':user},['name','type','enabled'],2)
    if len(rows) != 1 or rows[0]['type'] != 'User' or rows[0]['enabled'] != 1:
        deny()
    return user, rows[0]['name']


def current_rows(doctype, filters, fields, limit):
    if type(limit) is not int or not 1<=limit<=101:
        deny()
    return frappe.db.get_values(doctype,filters=filters,fieldname=fields,as_dict=True,
                                for_update=True,cache=False,limit=limit)


def one(doctype, filters, fields):
    rows = current_rows(doctype,filters,fields,2)
    if len(rows) > 1:
        deny()
    return rows[0] if rows else None


def checked(binding, user, identity):
    if binding.assistant_id != binding.name:
        deny()
    if (binding.native_owner != user or binding.site != config.site() or binding.state != 'active'
            or type(binding.ownership_version) is not int or binding.ownership_version != VERSION
            or binding.student_raven_user != identity or binding.owner_pseudonym!=policy.opaque('owner',user)):
        deny()
    identifier(binding.name)
    bot = frappe.get_doc('Raven Bot', binding.bot_id,for_update=True)
    raven = frappe.get_doc('Raven User', binding.bot_raven_user,for_update=True)
    if (bot.name != binding.bot_id or bot.raven_user != raven.name or bot.is_ai_bot
            or getattr(bot,'bot_functions',None) or getattr(bot,'openai_assistant_id',None)
            or getattr(bot,'openai_vector_store_id',None) or getattr(bot,'student_user',None)
            or raven.type != 'Bot' or raven.bot != bot.name or raven.enabled != 1 or getattr(raven,'user',None)):
        deny()
    identifier(bot.name)
    dm=conversations.parent(binding)
    if binding.parent_channel_id!=dm.name:
        deny()
    return binding


def current(*, lock=False, mutation=False):
    user, identity = session_owner(mutation=mutation)
    if lock:
        frappe.get_doc('User', user, for_update=True)
    row = one(OWNERSHIP, {'native_owner':user}, ['name'])
    if row is None:
        deny()
    binding = frappe.get_doc(OWNERSHIP,row['name'],for_update=True)
    return checked(binding,user,identity)


def display_name(full_name):
    if not isinstance(full_name,str) or not full_name.strip():
        deny()
    value = ' '.join(''.join(c for c in full_name if ord(c)>=32 and ord(c)!=127).split())
    if not value:
        deny()
    return value[:125].rstrip()+' Assistant'


def provision():
    """Reserved native creation with a private Raven User lifecycle capability.

    User row serializes races before an ownership row exists. Caller owns the
    transaction: failure must roll back all native lifecycle writes, never retry
    just one insert after a DuplicateEntryError. No foreign bot adoption.
    """
    user, identity = session_owner(mutation=True)
    native_user = frappe.get_doc('User',user,for_update=True)
    user,identity=session_owner(mutation=True)  # recheck after native User serialization
    existing = one(OWNERSHIP,{'native_owner':user},['name'])
    if existing:
        binding=checked(frappe.get_doc(OWNERSHIP,existing['name'],for_update=True),user,identity)
        lifecycle.sync_display(binding,display_name(native_user.full_name))
        return binding
    # Reservation precedes the nested native save; User lock serializes the
    # absent-row case. Unique owner/identity indexes remain required natively.
    assistant_id=str(uuid.uuid4())
    bot_id=str(uuid.uuid4())
    binding=storage.insert(OWNERSHIP,assistant_id,site=config.site(),assistant_id=assistant_id,
        native_owner=user,owner_pseudonym=policy.opaque('owner',user),student_raven_user=identity,
        bot_id=bot_id,bot_raven_user=bot_id,
        ownership_version=VERSION,state='pending')
    bot=lifecycle.create_reserved_bot(binding,display_name(native_user.full_name))
    binding.parent_channel_id=factories.create_parent(binding)
    # Validate exact native identities before activation, never adopt by display.
    binding.state='active'
    checked(binding,user,identity)
    with storage.trusted():
        binding.save(ignore_permissions=True)
    return checked(binding,user,identity)


def projection(binding):
    """C1 primitive projection; identity is rederived from persistent native state."""
    user,identity=session_owner()
    checked(binding,user,identity)
    return {'site':binding.site,'owner_pseudonym':binding.owner_pseudonym,
            'assistant_id':binding.assistant_id,'ownership_version':binding.ownership_version,
            'parent_channel_id':binding.parent_channel_id}
