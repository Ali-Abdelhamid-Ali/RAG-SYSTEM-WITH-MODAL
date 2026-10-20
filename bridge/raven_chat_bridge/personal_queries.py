"""Pinned native-shaped queries with relational managed exclusions before run."""
from contextlib import contextmanager
from contextvars import ContextVar

import frappe

from . import config,personal_ownership as o

_EXPORT=ContextVar('personal_export_exclusions',default=False)


@contextmanager
def export_scope():
    token=_EXPORT.set(True)
    try:yield
    finally:_EXPORT.reset(token)


def authority(user=None):
    """Current typed barrier shared by native SQL and QB, never a cached grant."""
    if _EXPORT.get() or not config.personal_enabled():return None
    if user is not None and user!=getattr(frappe.session,'user',None):return None
    try:binding=o.current()
    except (frappe.PermissionError,frappe.DoesNotExistError):return None
    fields=('name','assistant_id','native_owner','owner_pseudonym','site','ownership_version',
            'student_raven_user','bot_id','bot_raven_user','parent_channel_id')
    return {field:getattr(binding,field) for field in fields}


def _literal(value):
    if type(value) is int:return str(value)
    if not isinstance(value,str):o.deny()
    return frappe.db.escape(value)


def _valid(parts):
    # NULL/corrupt bindings must not turn NOT(valid) into SQL UNKNOWN.
    return 'COALESCE(('+ ' AND '.join(parts) +'),0)=1'


def owner_valid(p,current):
    if current is None:return '0=1'
    return _valid([p+'.'+field+'='+_literal(value) for field,value in current.items()]
                  +[p+".state='active'"])


def conversation_valid(c,p):
    root='pc_root';thread='pc_thread';member='pc_member'
    return _valid([
        c+'.ownership_id='+p+'.name',c+'.native_owner='+p+'.native_owner',
        c+'.site='+p+'.site',c+'.ownership_version='+p+'.ownership_version',
        c+".state='active'",c+'.conversation_id='+c+'.name',c+'.conversation_version=1',
        c+'.parent_channel_id='+p+'.parent_channel_id',
        'EXISTS (SELECT 1 FROM `tabRaven Message` '+root+' JOIN `tabRaven Channel` '+thread+
        ' ON '+thread+'.name='+c+'.channel_id WHERE '+root+'.name='+c+'.root_message_id AND '+
        root+'.owner='+p+'.native_owner AND '+root+'.channel_id='+p+'.parent_channel_id AND '+
        root+'.is_thread=1 AND '+root+'.is_bot_message=0 AND '+thread+'.channel_name='+root+'.name AND '+
        thread+".type='Private' AND "+thread+'.is_thread=1 AND '+thread+'.is_dm_thread=1 AND '+
        thread+'.is_ai_thread=0 AND '+thread+'.is_direct_message=0 AND '+thread+'.is_self_message=0 AND '+
        "COALESCE("+thread+".thread_bot,'')='' AND COALESCE("+thread+".workspace,'')='')",
        '(SELECT COUNT(*) FROM `tabRaven Channel Member` '+member+' WHERE '+member+'.channel_id='+c+'.channel_id)=2',
        'EXISTS (SELECT 1 FROM `tabRaven Channel Member` '+member+' WHERE '+member+'.channel_id='+c+'.channel_id AND '+member+'.user_id='+p+'.student_raven_user)',
        'EXISTS (SELECT 1 FROM `tabRaven Channel Member` '+member+' WHERE '+member+'.channel_id='+c+'.channel_id AND '+member+'.user_id='+p+'.bot_raven_user)'])


def _child_exclusion(selector,current):
    return ('NOT EXISTS (SELECT 1 FROM `tabAssistant Personal Conversation` c WHERE ('+selector+
        ') AND NOT EXISTS (SELECT 1 FROM `tabAssistant Personal Ownership` p WHERE p.name=c.ownership_id AND ('+
        owner_valid('p',current)+') AND ('+conversation_valid('c','p')+')))')


def condition(kind,column,current):
    """One authority definition, rendered as native SQL or a QB Criterion."""
    name=column('name')
    if kind in {'Raven Bot','Raven User','Raven Channel','Raven Message','Raven Channel Member'}:
        selectors={'Raven Bot':'p.bot_id='+name,'Raven User':'p.bot_raven_user='+name,
            'Raven Channel':'p.parent_channel_id='+name,
            'Raven Message':'p.parent_channel_id='+column('channel_id'),
            'Raven Channel Member':'p.parent_channel_id='+column('channel_id')+' OR p.bot_raven_user='+column('user_id')}
        valid=owner_valid('p',current)
        if kind=='Raven Channel Member':
            channel=column('channel_id');user=column('user_id')
            valid+=(' AND ('+user+' IN (p.student_raven_user,p.bot_raven_user)) AND ('+channel+'=p.parent_channel_id OR EXISTS ('+
                'SELECT 1 FROM `tabAssistant Personal Conversation` mc WHERE mc.ownership_id=p.name AND mc.channel_id='+channel+
                ' AND ('+conversation_valid('mc','p')+')))')
        denied='1=1' if current is None else 'NOT ('+valid+')'
        result='NOT EXISTS (SELECT 1 FROM `tabAssistant Personal Ownership` p WHERE ('+selectors[kind]+') AND ('+denied+'))'
        if kind=='Raven Channel':result+=' AND '+_child_exclusion('c.channel_id='+name,current)
        elif kind=='Raven Message':result+=' AND '+_child_exclusion('c.channel_id='+column('channel_id')+' OR c.root_message_id='+name,current)
        elif kind=='Raven Channel Member':result+=' AND '+_child_exclusion('c.channel_id='+column('channel_id'),current)
        return '('+result+')'
    if kind=='File':
        m='pf_message';c='pf_conversation'
        message_valid=('('+m+'.channel_id=p.parent_channel_id AND NOT EXISTS (SELECT 1 FROM `tabAssistant Personal Conversation` rc WHERE rc.root_message_id='+m+'.name AND NOT ('+conversation_valid('rc','p')+'))) OR EXISTS ('+
            'SELECT 1 FROM `tabAssistant Personal Conversation` '+c+' WHERE '+c+'.ownership_id=p.name AND '+c+'.channel_id='+m+'.channel_id AND ('+conversation_valid(c,'p')+'))')
        valid=_valid([owner_valid('p',current),"f.state='active'",'f.native_owner=p.native_owner','f.ownership_version=p.ownership_version',
            column('is_private')+'=1',column('content_hash')+'=f.content_hash',
            column('attached_to_doctype')+"='Raven Message'",column('attached_to_name')+'=f.message_id',
            'EXISTS (SELECT 1 FROM `tabRaven Message` '+m+' WHERE '+m+'.name=f.message_id AND '+m+'.channel_id=f.channel_id AND ('+message_valid+'))'])
        return ('NOT EXISTS (SELECT 1 FROM `tabAssistant Personal File` f WHERE f.native_file='+name+
                ' AND NOT EXISTS (SELECT 1 FROM `tabAssistant Personal Ownership` p WHERE p.name=f.ownership_id AND ('+valid+')))')
    references={'Raven Mention':'parent','Raven Message Links':'parent','Raven Pinned Messages':'message_id','Raven Message Reaction':'message'}
    if kind in references:
        return column(references[kind])+' IN (SELECT pm.name FROM `tabRaven Message` pm WHERE '+condition('Raven Message',lambda field:'pm.'+field,current)+')'
    o.deny()


def native_condition(kind,user=None):
    return condition(kind,lambda field:'`tab'+kind+'`.`'+field+'`',authority(user))


def criterion(kind,table):
    # Native PyPika expression, not a patched query runner. Framework Field
    # rendering supplies table aliases and identifier escaping.
    from pypika.terms import Criterion
    current=authority()
    class AuthorityCriterion(Criterion):
        def get_sql(self,**kwargs):
            options={**kwargs,'with_namespace':True}
            options.setdefault('quote_char','`')
            return '('+condition(kind,lambda field:getattr(table,field).get_sql(**options),current)+')'
    return AuthorityCriterion()


def scoped_from(table,kind):
    return frappe.qb.from_(table).where(criterion(kind,table))


# Source-derived native projections, restricted before pagination/aggregation.
@frappe.whitelist()
def raven_message_get_saved_messages(limit: int | None=None, start: int=0, search: str | None=None, channel_id: str | None=None):
    from raven.api import raven_message as native_raven_message
    '\n\tMessages liked (saved) by the user, permission-filtered.\n\n\tAll params optional — legacy callers (v2) pass none and get the full list in\n\tcreation ASC. The Later page paginates: `limit`/`start` window, newest first,\n\tserver-side `search` (message text) and `channel_id` filter — thread replies\n\tmatch their PARENT channel (a thread channel is named after its root message).\n\t'
    raven_message = frappe.qb.DocType('Raven Message')
    raven_channel = frappe.qb.DocType('Raven Channel')
    raven_channel_member = frappe.qb.DocType('Raven Channel Member')
    root_message = frappe.qb.DocType('Raven Message').as_('root_message')
    parent_channel = native_raven_message.Case().when(raven_channel.is_thread == 1, root_message.channel_id).else_(raven_message.channel_id)
    query = scoped_from(raven_message, 'Raven Message').join(raven_channel, native_raven_message.JoinType.left).on(raven_message.channel_id == raven_channel.name).join(raven_channel_member, native_raven_message.JoinType.left).on((raven_channel.name == raven_channel_member.channel_id) & (raven_channel_member.user_id == frappe.session.user)).join(root_message, native_raven_message.JoinType.left).on(root_message.name == raven_message.channel_id).select(raven_message.name, raven_message.owner, raven_message.creation, raven_message.text, raven_message.content, raven_message.channel_id, raven_message.file, raven_message.message_type, raven_message.message_reactions, raven_message._liked_by, raven_channel.workspace, raven_channel.is_thread, raven_message.thumbnail_width, raven_message.thumbnail_height, raven_message.is_bot_message, raven_message.bot, parent_channel.as_('parent_channel_id')).where(raven_message._liked_by.like(f'%"{frappe.session.user}"%')).where(raven_channel.type.isin(['Open', 'Public']) | raven_channel_member.user_id.isnotnull())
    if search:
        query = query.where(raven_message.text.like(f'%{search}%'))
    if channel_id:
        query = query.where(parent_channel == channel_id)
    if limit:
        query = query.orderby(raven_message.creation, order=native_raven_message.Order.desc).limit(native_raven_message.cint(limit)).offset(native_raven_message.cint(start))
    else:
        query = query.orderby(raven_message.creation, order=native_raven_message.Order.asc)
    return query.run(as_dict=True)

@frappe.whitelist()
def raven_message_get_unread_count_for_channels():
    from raven.api import raven_message as native_raven_message
    '\n\tFetch all channels where the user has unread messages > 0\n\t'
    channel = frappe.qb.DocType('Raven Channel')
    channel_member = frappe.qb.DocType('Raven Channel Member')
    message = frappe.qb.DocType('Raven Message')
    query = scoped_from(channel, 'Raven Channel').left_join(channel_member).on((channel.name == channel_member.channel_id) & (channel_member.user_id == frappe.session.user)).where(channel_member.user_id == frappe.session.user).where(channel.is_archived == 0).where(channel.is_thread == 0).where(message.message_type != 'System').where(message.creation > native_raven_message.Coalesce(channel_member.last_visit, '2000-11-11')).where(message.owner != frappe.session.user).left_join(message).on(channel.name == message.channel_id)
    channels_query = query.select(channel.name, channel.is_direct_message, native_raven_message.Count(native_raven_message.Coalesce(message.message_batch_id, message.name)).distinct().as_('unread_count')).groupby(channel.name, channel.is_direct_message).run(as_dict=True)
    return channels_query

@frappe.whitelist(methods=['GET'])
def threads_get_all_threads(workspace: str=None, content: str=None, channel_id: str=None, is_ai_thread: int=0, start_after: int=0, limit: int=10, only_show_unread: bool=False, fetch_members: bool=True):
    from raven.api import threads as native_threads
    "\n\tGet all the threads in which the user is a participant\n\t(We are not fetching the messages inside a thread here, just the main thread message,\n\tWe will fetch the messages inside a thread when the user clicks on 'View Thread')\n\t"
    channel = frappe.qb.DocType('Raven Channel')
    channel_member = frappe.qb.DocType('Raven Channel Member')
    message = frappe.qb.DocType('Raven Message').as_('message')
    thread_messages = frappe.qb.DocType('Raven Message').as_('thread_messages')
    query = scoped_from(channel, 'Raven Channel').select(channel.name, channel.workspace, channel.last_message_timestamp, channel.is_ai_thread, channel.is_dm_thread, message.name.as_('thread_message_id'), message.channel_id, message.message_type, message.text, message.content, message.file, message.poll_id, message.is_bot_message, message.bot, message.hide_link_preview, message.link_doctype, message.link_document, message.image_height, message.image_width, message.owner, message.creation, native_threads.Count(thread_messages.name).as_('reply_count')).left_join(message).on((message.is_thread == 1) & (message.name == channel.name)).left_join(channel_member).on((channel.name == channel_member.channel_id) & (channel_member.user_id == frappe.session.user)).left_join(thread_messages).on((channel.name == thread_messages.channel_id) & (thread_messages.message_type != 'System')).where(channel_member.user_id == frappe.session.user).where(channel.is_thread == 1).where(channel.is_ai_thread == is_ai_thread).limit(limit).offset(start_after).groupby(channel.name)
    if workspace:
        query = query.where((channel.workspace == workspace) | (channel.is_dm_thread == 1))
    if content:
        query = query.where(message.content.like(f'%{content}%'))
    if channel_id and channel_id != 'all':
        query = query.where(message.channel_id == channel_id)
    if only_show_unread == True or only_show_unread == 'true':
        query = query.where(channel.last_message_timestamp > native_threads.Coalesce(channel_member.last_visit, '2000-11-11'))
    query = query.orderby(channel.last_message_timestamp, order=native_threads.Order.desc)
    threads = query.run(as_dict=True)
    if fetch_members not in (False, 'false', 'False', 0, '0'):
        for thread in threads:
            if not thread['is_ai_thread'] and (not thread['is_dm_thread']):
                thread_members = native_threads.get_channel_members(thread['name'])
                thread['participants'] = [{'user_id': member} for member in thread_members]
    return threads

@frappe.whitelist(methods=['GET'])
def threads_get_other_threads(workspace: str=None, content: str=None, channel_id: str=None, is_ai_thread: int=0, start_after: int=0, limit: int=10, fetch_members: bool=True):
    from raven.api import threads as native_threads
    '\n\tGet all the threads in which the user is not a participant, but is a member of the channel\n\t'
    channel_member = frappe.qb.DocType('Raven Channel Member')
    thread_channel = frappe.qb.DocType('Raven Channel').as_('thread_channel')
    main_thread_message = frappe.qb.DocType('Raven Message').as_('main_thread_message')
    thread_channel_member = frappe.qb.DocType('Raven Channel Member').as_('thread_channel_member')
    thread_message = frappe.qb.DocType('Raven Message').as_('thread_message')
    query = scoped_from(thread_channel, 'Raven Channel').select(thread_channel.name, thread_channel.workspace, thread_channel.last_message_timestamp, thread_channel.is_ai_thread, thread_channel.is_dm_thread, main_thread_message.name.as_('thread_message_id'), main_thread_message.channel_id, main_thread_message.message_type, main_thread_message.text, main_thread_message.content, main_thread_message.file, main_thread_message.poll_id, main_thread_message.is_bot_message, main_thread_message.bot, main_thread_message.hide_link_preview, main_thread_message.link_doctype, main_thread_message.link_document, main_thread_message.image_height, main_thread_message.image_width, main_thread_message.owner, main_thread_message.creation, native_threads.Count(thread_message.name).as_('reply_count')).left_join(main_thread_message).on((main_thread_message.is_thread == 1) & (main_thread_message.name == thread_channel.name)).left_join(thread_message).on((thread_channel.name == thread_message.channel_id) & (thread_message.message_type != 'System')).left_join(channel_member).on((main_thread_message.channel_id == channel_member.channel_id) & (channel_member.user_id == frappe.session.user)).left_join(thread_channel_member).on((thread_channel.name == thread_channel_member.channel_id) & (thread_channel_member.user_id == frappe.session.user)).where(thread_channel.is_thread == 1).where(thread_channel.is_ai_thread == is_ai_thread).where(channel_member.user_id == frappe.session.user).where(thread_channel_member.user_id.isnull()).limit(limit).offset(start_after).groupby(thread_channel.name)
    if workspace:
        query = query.where((thread_channel.workspace == workspace) | (thread_channel.is_dm_thread == 1))
    if content:
        query = query.where(main_thread_message.content.like(f'%{content}%'))
    if channel_id and channel_id != 'all':
        query = query.where(main_thread_message.channel_id == channel_id)
    query = query.orderby(thread_channel.last_message_timestamp, order=native_threads.Order.desc)
    threads = query.run(as_dict=True)
    if fetch_members not in (False, 'false', 'False', 0, '0'):
        for thread in threads:
            if not thread['is_ai_thread'] and (not thread['is_dm_thread']):
                thread_members = native_threads.get_channel_members(thread['name'])
                thread['participants'] = [{'user_id': member} for member in thread_members]
    return threads

@frappe.whitelist(methods=['GET'])
def threads_get_unread_threads(workspace: str=None, thread_id: str=None):
    from raven.api import threads as native_threads
    '\n\tGet the number of threads in which the user is a participant and has unread messages > 0\n\t'
    channel = frappe.qb.DocType('Raven Channel')
    channel_member = frappe.qb.DocType('Raven Channel Member')
    message = frappe.qb.DocType('Raven Message')
    query = scoped_from(channel, 'Raven Channel').select(channel.name, channel.workspace, native_threads.Count(native_threads.Coalesce(message.message_batch_id, message.name)).distinct().as_('unread_count')).left_join(channel_member).on((channel.name == channel_member.channel_id) & (channel_member.user_id == frappe.session.user)).left_join(message).on(channel.name == message.channel_id).where(channel.is_thread == 1).where(channel.is_ai_thread == 0).where(message.message_type != 'System').where(message.creation > native_threads.Coalesce(channel_member.last_visit, '2000-11-11')).where(message.owner != frappe.session.user).where(channel_member.user_id == frappe.session.user).groupby(channel.name)
    if workspace:
        query = query.where((channel.workspace == workspace) | (channel.is_dm_thread == 1))
    if thread_id:
        query = query.where(channel.name == thread_id)
    return query.run(as_dict=True)

@frappe.whitelist(methods=['POST'])
def mentions_get_mentions(limit: int=10, start: int=0):
    from raven.api import mentions as native_mentions
    '\n\tGet the messages where the current user is mentioned - ordered by creation date\n\tAlso update the last mention viewed date if the start is 0\n\t'
    if start >= 100:
        return []
    mention = frappe.qb.DocType('Raven Mention')
    message = frappe.qb.DocType('Raven Message')
    channel = frappe.qb.DocType('Raven Channel')
    channel_member = frappe.qb.DocType('Raven Channel Member')
    workspace_member = frappe.qb.DocType('Raven Workspace Member')
    query = scoped_from(mention, 'Raven Mention').select(message.name, message.channel_id, channel.type.as_('channel_type'), channel.channel_name, channel.workspace, channel.is_thread, channel.is_direct_message, message.creation, message.message_type, message.owner, message.text).left_join(message).on(mention.parent == message.name).left_join(channel).on(message.channel_id == channel.name).left_join(channel_member).on((channel.name == channel_member.channel_id) & (channel_member.user_id == frappe.session.user)).left_join(workspace_member).on((channel.workspace == workspace_member.workspace) & (workspace_member.user == frappe.session.user)).where(mention.user == frappe.session.user).where(message.owner != frappe.session.user).where((channel_member.user_id == frappe.session.user) | (workspace_member.user == frappe.session.user) & (channel.type != 'Private')).orderby(message.creation, order=native_mentions.Order.desc).limit(limit).offset(start)
    result = query.run(as_dict=True)
    if start == 0:
        frappe.db.set_value('Raven User', {'user': frappe.session.user}, 'last_mention_viewed_on', frappe.utils.get_datetime(), update_modified=False)
    return result

@frappe.whitelist(methods=['GET'])
def mentions_get_unread_mention_count():
    from raven.api import mentions as native_mentions
    '\n\tGet the number of mentions for the current user since the last mention viewed date\n\t'
    last_mention_viewed_date = frappe.db.get_value('Raven User', {'user': frappe.session.user}, 'last_mention_viewed_on')
    if not last_mention_viewed_date:
        last_mention_viewed_date = '2025-02-28 00:00:00'
    mention = frappe.qb.DocType('Raven Mention')
    message = frappe.qb.DocType('Raven Message')
    channel = frappe.qb.DocType('Raven Channel')
    channel_member = frappe.qb.DocType('Raven Channel Member')
    workspace_member = frappe.qb.DocType('Raven Workspace Member')
    query = scoped_from(mention, 'Raven Mention').select(native_mentions.Count(mention.name).as_('mention_count')).left_join(message).on(mention.parent == message.name).left_join(channel).on(message.channel_id == channel.name).left_join(channel_member).on((channel.name == channel_member.channel_id) & (channel_member.user_id == frappe.session.user)).left_join(workspace_member).on((channel.workspace == workspace_member.workspace) & (workspace_member.user == frappe.session.user)).where(mention.user == frappe.session.user).where((channel_member.user_id == frappe.session.user) | (workspace_member.user == frappe.session.user) & (channel.type != 'Private')).where(message.creation > last_mention_viewed_date).where(message.owner != frappe.session.user)
    result = query.run(as_dict=True)
    if result:
        return result[0].mention_count
    else:
        return 0

def notifications_get_mention_notifications(limit, start, unread_only):
    from raven.api import notifications as native_notifications
    mention = frappe.qb.DocType('Raven Mention')
    message = frappe.qb.DocType('Raven Message')
    channel = frappe.qb.DocType('Raven Channel')
    channel_member = frappe.qb.DocType('Raven Channel Member')
    workspace_member = frappe.qb.DocType('Raven Workspace Member')
    query = scoped_from(mention, 'Raven Mention').select(mention.name, mention.is_read, mention.parent.as_('message_id'), message.channel_id, message.owner, message.creation, message.text, message.content, message.message_type, channel.type.as_('channel_type'), channel.channel_name, channel.workspace, channel.is_thread, channel.is_direct_message).join(message).on(mention.parent == message.name).join(channel).on(message.channel_id == channel.name).left_join(channel_member).on((channel.name == channel_member.channel_id) & (channel_member.user_id == frappe.session.user)).left_join(workspace_member).on((channel.workspace == workspace_member.workspace) & (workspace_member.user == frappe.session.user)).where(mention.user == frappe.session.user).where(message.owner != frappe.session.user).where((channel_member.user_id == frappe.session.user) | (workspace_member.user == frappe.session.user) & (channel.type != 'Private')).orderby(message.creation, order=native_notifications.Order.desc).limit(limit).offset(start)
    if unread_only:
        query = query.where(mention.is_read == 0)
    results = query.run(as_dict=True)
    for r in results:
        r['notification_type'] = 'mention'
    return results

def notifications_get_reaction_notifications(limit, start, unread_only):
    from raven.api import notifications as native_notifications
    user = frappe.session.user
    reaction = frappe.qb.DocType('Raven Message Reaction')
    message = frappe.qb.DocType('Raven Message')
    channel = frappe.qb.DocType('Raven Channel')
    channel_member = frappe.qb.DocType('Raven Channel Member')
    workspace_member = frappe.qb.DocType('Raven Workspace Member')
    access_condition = (channel_member.user_id == user) | (workspace_member.user == user) & (channel.type != 'Private')
    query = scoped_from(reaction, 'Raven Message Reaction').select(reaction.message.as_('name'), reaction.message.as_('message_id'), reaction.channel_id, native_notifications.Min(reaction.is_read).as_('is_read'), native_notifications.Max(reaction.creation).as_('creation'), message.owner, message.text, message.content, message.message_type, channel.type.as_('channel_type'), channel.channel_name, channel.workspace, channel.is_thread, channel.is_direct_message).join(message).on(reaction.message == message.name).join(channel).on(reaction.channel_id == channel.name).left_join(channel_member).on((channel.name == channel_member.channel_id) & (channel_member.user_id == user)).left_join(workspace_member).on((channel.workspace == workspace_member.workspace) & (workspace_member.user == user)).where(message.owner == user).where(reaction.owner != user).where(access_condition).groupby(reaction.message, reaction.channel_id, message.owner, message.text, message.content, message.message_type, channel.type, channel.channel_name, channel.workspace, channel.is_thread, channel.is_direct_message).orderby(native_notifications.Max(reaction.creation), order=native_notifications.Order.desc).limit(limit).offset(start)
    if unread_only:
        query = query.having(native_notifications.Min(reaction.is_read) == 0)
    results = query.run(as_dict=True)
    if not results:
        return []
    message_ids = [r['message_id'] for r in results]
    reaction_rows = scoped_from(reaction, 'Raven Message Reaction').select(reaction.message, reaction.owner, reaction.reaction, reaction.is_custom).where(reaction.message.isin(message_ids)).where(reaction.owner != user).orderby(reaction.creation, order=native_notifications.Order.desc).run(as_dict=True)
    reactors_by_message = {message_id: [] for message_id in message_ids}
    reactions_by_message = {message_id: [] for message_id in message_ids}
    seen_reactions = {message_id: set() for message_id in message_ids}
    for row in reaction_rows:
        msg_id = row['message']
        reactors_by_message[msg_id].append(row['owner'])
        if row['reaction'] not in seen_reactions[msg_id]:
            seen_reactions[msg_id].add(row['reaction'])
            reactions_by_message[msg_id].append({'reaction': row['reaction'], 'is_custom': row['is_custom']})
    for r in results:
        r['notification_type'] = 'reaction'
        r['reactors'] = list(dict.fromkeys(reactors_by_message[r['message_id']]))
        r['reactions'] = reactions_by_message[r['message_id']]
    return results

@frappe.whitelist(methods=['GET'])
def notifications_get_notifications(notification_type: str=None, limit: int=10, start: int=0, unread_only: bool=False):
    from raven.api import notifications as native_notifications
    "\n\tGet notifications for the current user.\n\tnotification_type: 'mention' | 'reaction' | None (both, merged, sorted by creation)\n\tunread_only: True to return only unread items\n\tlimit: max results (capped at 100)\n\tstart: offset for pagination\n\t"
    limit = min(int(limit), 100)
    if notification_type == 'mention':
        return notifications_get_mention_notifications(limit, start, unread_only)
    elif notification_type == 'reaction':
        return notifications_get_reaction_notifications(limit, start, unread_only)
    else:
        fetch = limit + start
        mentions = notifications_get_mention_notifications(fetch, 0, unread_only)
        reactions = notifications_get_reaction_notifications(fetch, 0, unread_only)
        merged = mentions + reactions
        merged.sort(key=lambda x: x['creation'], reverse=True)
        return merged[start:start + limit]

@frappe.whitelist(methods=['GET'])
def notifications_get_unread_notification_message_ids():
    from raven.api import notifications as native_notifications
    '\n\tDistinct message ids that carry an unread notification for the current user — unread\n\tmentions of them, plus messages of theirs with any unread reaction. Same access filters\n\tas get_notifications so the set agrees with the list.\n\n\tReplaces the old count endpoint: the client keeps this set in a store, derives the badge\n\tfrom its size, and marks entries read as the messages scroll into view. The set is\n\tnaturally small (unread notifications), so ids cost barely more than the count did —\n\tthe reaction half of the old count already fetched these ids just to len() them.\n\t'
    user = frappe.session.user
    mention = frappe.qb.DocType('Raven Mention')
    reaction = frappe.qb.DocType('Raven Message Reaction')
    message = frappe.qb.DocType('Raven Message')
    channel = frappe.qb.DocType('Raven Channel')
    channel_member = frappe.qb.DocType('Raven Channel Member')
    workspace_member = frappe.qb.DocType('Raven Workspace Member')
    access_condition = (channel_member.user_id == user) | (workspace_member.user == user) & (channel.type != 'Private')
    mention_rows = scoped_from(mention, 'Raven Mention').select(message.name).join(message).on(mention.parent == message.name).join(channel).on(message.channel_id == channel.name).left_join(channel_member).on((channel.name == channel_member.channel_id) & (channel_member.user_id == user)).left_join(workspace_member).on((channel.workspace == workspace_member.workspace) & (workspace_member.user == user)).where(mention.user == user).where(mention.is_read == 0).where(message.owner != user).where(access_condition).distinct().run(pluck=True)
    reaction_rows = scoped_from(reaction, 'Raven Message Reaction').select(reaction.message).join(message).on(reaction.message == message.name).join(channel).on(reaction.channel_id == channel.name).left_join(channel_member).on((channel.name == channel_member.channel_id) & (channel_member.user_id == user)).left_join(workspace_member).on((channel.workspace == workspace_member.workspace) & (workspace_member.user == user)).where(message.owner == user).where(reaction.owner != user).where(reaction.is_read == 0).where(access_condition).distinct().run(pluck=True)
    return list(dict.fromkeys([*mention_rows, *reaction_rows]))

def search_channel_access_condition(perm_channel, perm_member, workspace_member, user):
    from raven.api import search as native_search
    "\n\tThe access rule get_channel_list applies, as a WHERE condition for\n\tdirect-DB search queries. DMs need channel membership. Everything else\n\tneeds WORKSPACE membership — an Open channel is open to its workspace,\n\tnot the whole site — plus channel membership when the channel is\n\tPrivate.\n\n\tCallers must LEFT join perm_member and workspace_member against the\n\tchannel this condition checks. For thread messages that is the\n\tthread's PARENT channel — thread channels carry no workspace of their\n\town.\n\t"
    return (perm_channel.is_direct_message == 1) & (perm_member.user_id == user) | (workspace_member.user == user) & ((perm_channel.type != 'Private') | (perm_member.user_id == user))

@frappe.whitelist(methods=['GET'])
def search_get_channel_files(channel_id: str, search_text: str | None=None, limit: int=20, cursor_creation: str | None=None, cursor_id: str | None=None):
    from raven.api import search as native_search
    "List a channel's File/Image messages straight from MariaDB.\n\n\tThe channel Files tab used the SQLite search index, which is updated by a\n\tbackground queue every ~5 minutes — so a just-uploaded file did not appear\n\tuntil the queue ran (even on refresh). This reads the source of truth, so\n\ta new file shows up immediately.\n\n\tKeyset pagination on (creation, name) DESC: pass the last row's creation and\n\tname to get the next page — stable when new messages arrive between pages.\n\t`search_text` is a filename LIKE (the field stores the file's path/URL).\n\t"
    if not frappe.has_permission(doctype='Raven Channel', doc=channel_id, ptype='read'):
        frappe.throw(native_search._('You do not have permission to access this channel'), frappe.PermissionError)
    message = frappe.qb.DocType('Raven Message')
    query = scoped_from(message, 'Raven Message').select(message.name.as_('id'), message.file.as_('internal_link'), message.message_type, message.file_size, message.file_thumbnail, message.thumbnail_width, message.thumbnail_height, message.owner.as_('author'), message.creation).where(message.channel_id == channel_id).where(message.message_type.isin(['File', 'Image'])).orderby(message.creation, order=native_search.Order.desc).orderby(message.name, order=native_search.Order.desc).limit(int(limit))
    if search_text:
        query = query.where(message.file.like(f'%{search_text}%'))
    if cursor_creation:
        if cursor_id:
            query = query.where((message.creation < cursor_creation) | (message.creation == cursor_creation) & (message.name < cursor_id))
        else:
            query = query.where(message.creation < cursor_creation)
    return query.run(as_dict=True)

@frappe.whitelist()
def search_get_search_result(filter_type: str, search_text: str | None=None, from_user: str | None=None, in_channel: str | None=None, saved: bool=False, date: str | None=None, file_type: str | None=None, message_type: str | None=None, channel_type: str | None=None, my_channel_only: bool=False):
    from raven.api import search as native_search
    channel_member = frappe.qb.DocType('Raven Channel Member')
    channel = frappe.qb.DocType('Raven Channel')
    message = frappe.qb.DocType('Raven Message')
    file_doc = frappe.qb.DocType('File')
    workspace_member = frappe.qb.DocType('Raven Workspace Member')
    thread_root = frappe.qb.DocType('Raven Message').as_('thread_root')
    perm_channel = frappe.qb.DocType('Raven Channel').as_('perm_channel')
    file_extensions = {'pdf': 'pdf', 'doc': ['doc', 'docx', 'odt', 'ott', 'rtf', 'txt', 'dot', 'dotx', 'docm', 'dotm', 'pages'], 'ppt': ['ppt', 'pptx', 'odp', 'otp', 'pps', 'ppsx', 'pot', 'potx', 'pptm', 'ppsm', 'potm', 'ppam', 'ppa', 'key'], 'xls': ['xls', 'xlsx', 'csv', 'ods', 'ots', 'xlsb', 'xlsm', 'xlt', 'xltx', 'xltm', 'xlam', 'xla', 'numbers']}
    query = scoped_from(message, 'Raven Message').select(message.name, message.file, message.owner, message.creation, message.message_type, message.channel_id, message.text, message.content, channel.workspace).join(channel, native_search.JoinType.left).on(message.channel_id == channel.name).join(thread_root, native_search.JoinType.left).on(thread_root.name == channel.name).join(perm_channel, native_search.JoinType.left).on(perm_channel.name == native_search.Case().when(channel.is_thread == 1, thread_root.channel_id).else_(channel.name)).join(channel_member, native_search.JoinType.left).on((channel_member.channel_id == perm_channel.name) & (channel_member.user_id == frappe.session.user)).join(workspace_member, native_search.JoinType.left).on((workspace_member.workspace == perm_channel.workspace) & (workspace_member.user == frappe.session.user)).join(file_doc, native_search.JoinType.left).on(message.name == file_doc.attached_to_name).where(search_channel_access_condition(perm_channel, channel_member, workspace_member, frappe.session.user))
    if filter_type == 'File':
        query = query.where(message.message_type != 'Text' or message.message_type != 'Poll').distinct()
    if filter_type == 'Message':
        query = query.where(message.message_type == 'Text').distinct()
    if filter_type == 'Channel':
        query = scoped_from(channel, 'Raven Channel').select(channel.name, channel.owner, channel.creation, channel.type, channel.channel_name, channel.channel_description, channel.is_archived).join(channel_member, native_search.JoinType.left).on((channel_member.channel_id == channel.name) & (channel_member.user_id == frappe.session.user)).join(workspace_member, native_search.JoinType.left).on((workspace_member.workspace == channel.workspace) & (workspace_member.user == frappe.session.user)).where(channel.is_direct_message == 0).where(channel.is_thread == 0).where((workspace_member.user == frappe.session.user) & ((channel.type != 'Private') | (channel_member.user_id == frappe.session.user))).distinct()
    if search_text:
        if filter_type == 'File':
            query = query.where(message.file.like('/private/files/%' + search_text + '%'))
        elif filter_type == 'Message':
            query = query.where(message.content.like('%' + search_text + '%'))
        elif filter_type == 'Channel':
            query = query.where(channel.channel_name.like('%' + search_text + '%'))
    if from_user:
        query = query.where(message.owner == from_user)
    if in_channel:
        query = query.where(message.channel_id == in_channel)
    if date:
        query = query.where(message.creation > date)
    if message_type:
        query = query.where(message.message_type == message_type)
    if filter_type == 'File':
        if file_type:
            if file_type == 'image':
                query = query.where(message.message_type == 'Image')
            elif file_type == 'pdf':
                query = query.where(file_doc.file_type == 'pdf')
            else:
                extensions = file_extensions.get(file_type)
                if extensions:
                    query = query.where(file_doc.file_type.isin(extensions))
        else:
            query = query.where(message.message_type.isin(['Image', 'File']))
    if channel_type:
        query = query.where(channel.type == channel_type)
    if my_channel_only == 'true':
        query = query.where((channel.type == 'Open') | (channel_member.user_id == frappe.session.user))
    if saved == 'true':
        query = query.where(message._liked_by.like(f'%{frappe.session.user}%'))
    return query.limit(20).offset(0).run(as_dict=True)

@frappe.whitelist(methods=['GET'])
def search_search_links(search_text: str | None=None, channel_id: str | None=None, parent_channel_id: str | None=None, owner: str | None=None, channel_type: str | None=None, is_direct_message: int | None=None, is_thread_message: int | None=None, is_pinned: int | None=None, is_bot_message: int | None=None, bot: str | None=None, mentions: str | None=None, mentions_me: int | None=None, saved: int | None=None, has_reactions: int | None=None, providers: str | None=None, start_after: int=0, limit: int=20):
    from raven.api import search as native_search
    "\n\tSearch through message links, with their stored previews when the\n\tpipeline has one. Based on the Raven Message Links child table, so a\n\tlink is searchable the moment its message is saved — including links\n\tthat never get preview docs (meeting links, Raven's own links).\n\t`providers` is a JSON list of provider names (the child rows carry the\n\tprovider, precomputed at message save).\n\t"
    user = frappe.session.user
    link_preview = frappe.qb.DocType('Raven Link Preview')
    msg_link = frappe.qb.DocType('Raven Message Links')
    message = frappe.qb.DocType('Raven Message')
    channel = frappe.qb.DocType('Raven Channel')
    channel_member = frappe.qb.DocType('Raven Channel Member')
    workspace_member = frappe.qb.DocType('Raven Workspace Member')
    thread_root = frappe.qb.DocType('Raven Message').as_('thread_root')
    perm_channel = frappe.qb.DocType('Raven Channel').as_('perm_channel')
    query = scoped_from(msg_link, 'Raven Message Links').left_join(link_preview).on(link_preview.url == msg_link.normalized_url).inner_join(message).on((message.name == msg_link.parent) & (msg_link.parenttype == 'Raven Message')).inner_join(channel).on(channel.name == message.channel_id).left_join(thread_root).on(thread_root.name == channel.name).left_join(perm_channel).on(perm_channel.name == native_search.Case().when(channel.is_thread == 1, thread_root.channel_id).else_(channel.name)).left_join(channel_member).on((channel_member.channel_id == perm_channel.name) & (channel_member.user_id == user)).left_join(workspace_member).on((workspace_member.workspace == perm_channel.workspace) & (workspace_member.user == user)).select(message.name.as_('id'), message.channel_id, message.creation, message.owner.as_('author'), message.is_bot_message, message.bot, message.content, channel.is_direct_message, channel.is_thread, channel.type.as_('channel_type'), thread_root.channel_id.as_('parent_channel_id'), msg_link.url.as_('url'), msg_link.provider, link_preview.title, link_preview.description, link_preview.image, link_preview.site_name).where(search_channel_access_condition(perm_channel, channel_member, workspace_member, user)).distinct()
    if search_text:
        like = f'%{search_text}%'
        query = query.where(link_preview.title.like(like) | link_preview.description.like(like) | link_preview.site_name.like(like) | msg_link.url.like(like))
    if providers:
        provider_list = native_search.json.loads(providers) if isinstance(providers, str) else providers
        if provider_list:
            query = query.where(msg_link.provider.isin(provider_list))
    if channel_id:
        query = query.where(message.channel_id == channel_id)
    if parent_channel_id:
        resolved_parent = native_search.Case().when(channel.is_thread == 1, thread_root.channel_id).else_(message.channel_id)
        query = query.where(resolved_parent == parent_channel_id)
    if owner:
        query = query.where(message.owner == owner)
    if channel_type:
        query = query.where(channel.type == channel_type)
    if is_direct_message is not None:
        query = query.where(channel.is_direct_message == int(is_direct_message))
    if is_thread_message is not None:
        query = query.where(channel.is_thread == int(is_thread_message))
    if is_bot_message is not None:
        query = query.where(message.is_bot_message == int(is_bot_message))
    if bot:
        query = query.where(message.bot == bot)
    if is_pinned:
        pinned = frappe.qb.DocType('Raven Pinned Messages')
        query = query.where(scoped_from(pinned, 'Raven Pinned Messages').select(pinned.name).where(pinned.message_id == message.name).exists())
    if mentions_me:
        mention = frappe.qb.DocType('Raven Mention')
        query = query.where(scoped_from(mention, 'Raven Mention').select(mention.name).where((mention.parent == message.name) & (mention.user == user)).exists())
    elif mentions:
        mention = frappe.qb.DocType('Raven Mention')
        query = query.where(scoped_from(mention, 'Raven Mention').select(mention.name).where((mention.parent == message.name) & (mention.user == mentions)).exists())
    if saved:
        query = query.where(message._liked_by.like(f'%"{user}"%'))
    if has_reactions:
        query = query.where(message.message_reactions.notnull() & (message.message_reactions != '{}'))
    query = query.orderby(message.creation, order=native_search.Order.desc).limit(int(limit)).offset(int(start_after))
    results = query.run(as_dict=True)
    return results


@frappe.whitelist()
def raven_message_get_timeline_message_content(doctype: str, docname: str | int):
    from raven.api import raven_message as native_raven_message
    channel = frappe.qb.DocType('Raven Channel')
    channel_member = frappe.qb.DocType('Raven Channel Member')
    message = frappe.qb.DocType('Raven Message')
    user = frappe.qb.DocType('User')
    query = scoped_from(message, 'Raven Message').select(message.creation, message.owner, message.name, message.text, message.file, channel.name.as_('channel_id'), channel.channel_name, channel.type, channel.is_direct_message, user.full_name, channel.is_self_message, channel.dm_user_1, channel.dm_user_2).join(channel).on(message.channel_id == channel.name).join(channel_member).on((message.channel_id == channel_member.channel_id) & (message.owner == channel_member.user_id)).join(user).on(message.owner == user.name).where((channel.type != 'Private') | (channel_member.user_id == frappe.session.user)).where(message.link_doctype == doctype).where(message.link_document == str(docname))
    data = query.run(as_dict=True)
    timeline_contents = []
    for log in data:
        if log.is_direct_message:
            peer_user_id = native_raven_message.get_peer_user_id_from_dm_users(log)
            if peer_user_id:
                log['peer_user'] = frappe.db.get_value('User', peer_user_id, 'full_name')
        timeline_contents.append({'icon': 'share', 'is_card': True, 'creation': log.creation, 'template': 'send_message', 'template_data': log})
    return timeline_contents
