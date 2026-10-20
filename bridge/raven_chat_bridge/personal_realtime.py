"""Managed publications go only to a freshly checked owner's native user room."""
import frappe

from . import config,personal_ownership as o,personal_visibility as v,personal_subjects as subjects,personal_generic as generic,personal_messages as messages,personal_native_adapters as adapters,personal_queries as queries


def managed(doc):
    if doc.doctype in subjects.REFERENCES:
        target,field=subjects.REFERENCES[doc.doctype]
        return subjects.managed(target,doc.get(field))
    return bool(v.graph(doc)[0])


def owner(doc):
    if doc.doctype in subjects.REFERENCES:
        target,field=subjects.REFERENCES[doc.doctype]
        doc=subjects.doc(target,doc.get(field))
    owners,threads,_=v.graph(doc)
    if not owners:return None
    binding,_=v.checked_graph(owners,threads)
    return binding.native_owner


def publish(doc,event,message=None,**kwargs):
    """Recheck at delivery callback; never reuse a native doc/global room."""
    if doc.doctype in subjects.REFERENCES:
        target,field=subjects.REFERENCES[doc.doctype]
        doc=subjects.doc(target,doc.get(field))
    identifier=getattr(doc,'channel_id',None) or doc.name
    kind='Raven Channel' if getattr(doc,'channel_id',None) else doc.doctype
    def emit():
        current=subjects.doc(kind,identifier)
        try:recipient=owner(current)
        except frappe.PermissionError:return
        if recipient:frappe.publish_realtime(event,message,user=recipient)
    frappe.db.after_commit.add(emit)


def notify(doc):
    if not managed(doc):return False
    publish(doc,'doc_update',{'doctype':doc.doctype,'name':doc.name,'modified':str(doc.modified)})
    return True


@frappe.whitelist(methods=['GET'])
def check_packet(event,doctype=None,name=None,socket_user=None):
    events={'raven_channel_typing','raven_channel_typing_stopped','raven_channel_get_typers','doc_open','doc_close','doc_subscribe','doc_unsubscribe','doctype_subscribe','doctype_unsubscribe'}
    if socket_user!=getattr(frappe.session,'user',None):o.deny()
    if event not in events or not isinstance(doctype,str):o.deny()
    if not name:
        return {'managed':generic.doctype_guard.is_private_doctype(doctype),'allowed':not generic.doctype_guard.is_private_doctype(doctype)}
    if not isinstance(name,str) or len(name)>140:o.deny()
    is_managed=subjects.managed(doctype,name)
    if is_managed:
        try:subjects.require(doctype,name)
        except frappe.PermissionError:return {'managed':True,'allowed':False}
    return {'managed':is_managed,'allowed':True}


class PersonalChannelMixin:
    def on_trash(self):
        if managed(self):o.deny()
        parent=getattr(super(),'on_trash',None)
        if parent:return parent()

    @staticmethod
    def get_list(query):
        return query.where(queries.criterion('Raven Channel',frappe.qb.DocType('Raven Channel')))

    def validate(self):
        messages.pins(self)
        return super().validate()

    def on_update(self):
        if not managed(self):return super().on_update()
        publish(self,'channel_list_updated',{'channel_id':self.name})

    def notify_update(self):
        if not notify(self):return super().notify_update()


class PersonalMemberMixin:
    def on_trash(self):
        if managed(self):o.deny()
        parent=getattr(super(),'on_trash',None)
        if parent:return parent()

    @staticmethod
    def get_list(query):
        return query.where(queries.criterion('Raven Channel Member',frappe.qb.DocType('Raven Channel Member')))

    def invalidate_channel_members_cache(self):
        if not managed(self):return super().invalidate_channel_members_cache()
        # Native helper combines this cache deletion with an unsafe global emit.
        key='raven:channel_members:'+self.channel_id
        frappe.cache().delete_value(key)
        frappe.db.after_commit.add(lambda:frappe.cache().delete_value(key))
        publish(self,'channel_members_updated',{'channel_id':self.channel_id})

    def notify_update(self):
        if not notify(self):return super().notify_update()


class PersonalBotMixin:
    def on_trash(self):
        if managed(self):o.deny()
        parent=getattr(super(),'on_trash',None)
        if parent:return parent()

    @staticmethod
    def get_list(query):
        return query.where(queries.criterion('Raven Bot',frappe.qb.DocType('Raven Bot')))

    def notify_update(self):
        if not notify(self):return super().notify_update()


class PersonalMessageMixin:
    @staticmethod
    def get_list(query):
        return query.where(queries.criterion('Raven Message',frappe.qb.DocType('Raven Message')))

    def extract_mentions(self,soup):
        if managed(self):
            binding=o.current()
            for node in soup.find_all('span',attrs={'data-type':'userMention'}):
                if node.get('data-id') not in {binding.student_raven_user,binding.bot_raven_user}:o.deny()
        return super().extract_mentions(soup)

    def notify_update(self):
        if not notify(self):return super().notify_update()

    def before_validate(self):
        if managed(self) and not adapters._admit(self,'before_validate'):v.guard_document(self)
        return super().before_validate()

    def before_insert(self):
        if self.linked_message:subjects.reference('Raven Message',self.linked_message,self.channel_id)
        return super().before_insert()

    def queue_link_preview_processing(self):
        if not managed(self):return super().queue_link_preview_processing()

    def handle_ai_message(self):
        if not managed(self):return super().handle_ai_message()

    def publish_deprecated_event_for_desk(self):
        if not managed(self):
            return super().publish_deprecated_event_for_desk()
        from raven.raven_messaging.doctype.raven_message import raven_message as native
        publish(self, 'message_updated', {'channel_id': self.channel_id, 'sender': frappe.session.user, 'message_id': self.name, 'message_batch_id': self.message_batch_id}, doctype='Raven Channel', docname=self.channel_id, after_commit=True)

    def publish_unread_count_event(self, event_type, last_message_details=None, last_message_timestamp=None, last_message_cleared=False):
        if not managed(self):
            return super().publish_unread_count_event(event_type=event_type, last_message_details=last_message_details, last_message_timestamp=last_message_timestamp, last_message_cleared=last_message_cleared)
        from raven.raven_messaging.doctype.raven_message import raven_message as native
        channel_doc = frappe.get_cached_doc('Raven Channel', self.channel_id)
        timestamp = last_message_timestamp or self.creation
        if channel_doc.is_direct_message:
            if not channel_doc.is_self_message:
                peer_user_id = native.get_peer_user_id_from_dm_users(channel_doc, relative_to=self.owner)
                peer_type = frappe.get_cached_value('Raven User', peer_user_id, 'type') if peer_user_id else None
                if peer_type == 'User':
                    publish(self, 'raven:unread_channel_count_updated', {'channel_id': self.channel_id, 'play_sound': True, 'sent_by': self.owner, 'is_dm_channel': True, 'last_message_timestamp': timestamp, 'last_message_details': last_message_details, 'last_message_cleared': last_message_cleared, 'event_type': event_type}, user=peer_user_id, after_commit=True)
            publish(self, 'raven:unread_channel_count_updated', {'channel_id': self.channel_id, 'play_sound': False, 'is_dm_channel': True, 'sent_by': self.owner, 'last_message_timestamp': timestamp, 'last_message_details': last_message_details, 'last_message_cleared': last_message_cleared, 'event_type': event_type}, user=self.owner, after_commit=True)
        elif channel_doc.is_thread:
            reply_count = native.refresh_thread_reply_count(self.channel_id)
            is_delete = event_type == 'message_deleted'
            if not is_delete:
                self.add_mentioned_users_to_thread()
            payload = {'channel_id': self.channel_id, 'sent_by': self.owner, 'number_of_replies': reply_count}
            if not is_delete:
                payload['last_message_timestamp'] = self.creation
            publish(self, 'thread_reply', payload, after_commit=True, room=native.get_raven_room())
            for member in native.get_channel_members(self.channel_id):
                publish(self, 'raven:unread_thread_count_updated', {'channel_id': self.channel_id, 'sent_by': self.owner, 'last_message_timestamp': self.creation, 'event_type': event_type}, user=member, after_commit=True)
        else:
            publish(self, 'raven:unread_channel_count_updated', {'channel_id': self.channel_id, 'play_sound': False, 'sent_by': self.owner, 'is_dm_channel': False, 'is_thread': channel_doc.is_thread, 'last_message_timestamp': timestamp, 'event_type': event_type}, after_commit=True, room=native.get_raven_room())

    def update_channel_last_message_on_edit(self):
        if not managed(self):
            return super().update_channel_last_message_on_edit()
        from raven.raven_messaging.doctype.raven_message import raven_message as native
        "\n\t\tIf this message is still the channel's LAST message, rewrite the stored\n\t\tteaser (last_message_details) with the edited content — otherwise the DM\n\t\tsidebar keeps showing the old text. The timestamp is deliberately left\n\t\tuntouched: an edit must not move the conversation up the list.\n\n\t\tNOT publish_unread_count_event: its thread branch refreshes reply counts\n\t\tand pings every participant's thread badge — side effects a plain edit\n\t\tmust not trigger. Only DMs get a live event here, because the DM list is\n\t\tthe only surface that renders the teaser TEXT; regular-channel events\n\t\tdeliberately never carry message content (they broadcast to everyone).\n\t\t"
        if frappe.db.get_value('Raven Channel', self.channel_id, 'last_message_id') != self.name:
            return
        message_details = native.json.dumps({'message_id': self.name, 'content': self.content, 'message_type': self.message_type, 'owner': self.owner, 'is_bot_message': self.is_bot_message, 'bot': self.bot})
        raven_channel = frappe.qb.DocType('Raven Channel')
        frappe.qb.update(raven_channel).where((raven_channel.name == self.channel_id) & (raven_channel.last_message_id == self.name)).set(raven_channel.last_message_details, message_details).run()
        channel_doc = frappe.get_cached_doc('Raven Channel', self.channel_id)
        if not channel_doc.is_direct_message:
            return
        payload = {'channel_id': self.channel_id, 'play_sound': False, 'sent_by': self.owner, 'is_dm_channel': True, 'last_message_details': message_details, 'event_type': 'message_edited'}
        if not channel_doc.is_self_message:
            peer_user_id = native.get_peer_user_id_from_dm_users(channel_doc, relative_to=self.owner)
            peer_type = frappe.get_cached_value('Raven User', peer_user_id, 'type') if peer_user_id else None
            if peer_type == 'User':
                publish(self, 'raven:unread_channel_count_updated', payload, user=peer_user_id, after_commit=True)
        publish(self, 'raven:unread_channel_count_updated', payload, user=self.owner, after_commit=True)

    def on_update(self):
        if not managed(self):
            return super().on_update()
        from raven.raven_messaging.doctype.raven_message import raven_message as native
        self.queue_link_preview_processing()
        self.publish_deprecated_event_for_desk()
        if self.message_type != 'System' and (not self.flags.is_ai_streaming):
            old_doc = self.get_doc_before_save()
            if old_doc and old_doc.content != self.content:
                self.update_channel_last_message_on_edit()
        if self.is_edited or self.is_thread or self.flags.editing_metadata:
            publish(self, 'message_edited', {'channel_id': self.channel_id, 'sender': frappe.session.user, 'message_id': self.name, 'message_details': {'text': self.text, 'content': self.content, 'channel_id': self.channel_id, 'file': self.file, 'file_size': self.file_size, 'links': self.links, 'poll_id': self.poll_id, 'message_type': self.message_type, 'is_edited': 1 if self.is_edited else 0, 'is_thread': self.is_thread, 'is_forwarded': self.is_forwarded, 'is_reply': self.is_reply, 'modified': self.modified, 'linked_message': self.linked_message, 'replied_message_details': self.replied_message_details, 'link_doctype': self.link_doctype, 'link_document': self.link_document, 'message_reactions': self.message_reactions, 'is_bot_message': self.is_bot_message, 'bot': self.bot, 'hide_link_preview': self.hide_link_preview, 'blurhash': self.blurhash, 'message_batch_id': self.message_batch_id}}, doctype='Raven Channel', docname=self.channel_id)
        else:
            after_commit = False
            if self.message_type == 'File' or self.message_type == 'Image':
                after_commit = True
                if not self.file:
                    return
            if self.message_type == 'Poll' or (self.link_doctype and self.link_document):
                after_commit = True
            publish(self, 'message_created', {'channel_id': self.channel_id, 'sender': frappe.session.user, 'message_id': self.name, 'message_details': {'text': self.text, 'channel_id': self.channel_id, 'content': self.content, 'file': self.file, 'file_size': self.file_size, 'links': self.links, 'message_type': self.message_type, 'is_edited': 1 if self.is_edited else 0, 'is_thread': self.is_thread, 'is_forwarded': self.is_forwarded, 'is_reply': self.is_reply, 'poll_id': self.poll_id, 'creation': self.creation, 'owner': self.owner, 'modified_by': self.modified_by, 'modified': self.modified, 'linked_message': self.linked_message, 'replied_message_details': self.replied_message_details, 'link_doctype': self.link_doctype, 'link_document': self.link_document, 'message_reactions': self.message_reactions, 'thumbnail_width': self.thumbnail_width, 'thumbnail_height': self.thumbnail_height, 'file_thumbnail': self.file_thumbnail, 'image_width': self.image_width, 'image_height': self.image_height, 'name': self.name, 'is_bot_message': self.is_bot_message, 'bot': self.bot, 'hide_link_preview': self.hide_link_preview, 'blurhash': self.blurhash, 'message_batch_id': self.message_batch_id, 'json': self.json}}, doctype='Raven Channel', docname=self.channel_id, after_commit=after_commit)
            if self.message_type == 'File' or self.message_type == 'Image':
                if self.file:
                    self.handle_ai_message()

    def on_trash(self):
        if not managed(self):
            return super().on_trash()
        from raven.raven_messaging.doctype.raven_message import raven_message as native
        v.guard_document(self, ptype='delete')
        frappe.db.delete('Raven Message Reaction', {'message': self.name})
        frappe.db.delete('Raven Reminder', {'message': self.name})
        frappe.db.delete('Raven Scheduled Message', {'sent_message': self.name})
        for mention in self.mentions or []:
            if mention.user and mention.user != self.owner:
                publish(self, 'raven_mention', {'message_id': self.name, 'removed': True}, user=mention.user, after_commit=True)
        if self.message_reactions and (not self.is_bot_message):
            publish(self, 'raven_reaction_notification', {'message_id': self.name, 'removed': True}, user=self.owner, after_commit=True)
        if frappe.db.get_value('Raven Channel', self.channel_id, 'last_message_id') == self.name:
            previous = frappe.db.get_all('Raven Message', filters={'channel_id': self.channel_id, 'name': ('!=', self.name), 'message_type': ('!=', 'System')}, fields=['name', 'creation', 'content', 'message_type', 'owner', 'is_bot_message', 'bot'], order_by='creation desc, name desc', limit=1)
            if previous:
                prev = previous[0]
                details = native.json.dumps({'message_id': prev.name, 'content': prev.content, 'message_type': prev.message_type, 'owner': prev.owner, 'is_bot_message': prev.is_bot_message, 'bot': prev.bot})
                frappe.db.set_value('Raven Channel', self.channel_id, {'last_message_timestamp': prev.creation, 'last_message_details': details, 'last_message_id': prev.name})
                self.flags.recomputed_last_message = {'details': details, 'timestamp': prev.creation}
            else:
                frappe.db.set_value('Raven Channel', self.channel_id, {'last_message_timestamp': None, 'last_message_details': None, 'last_message_id': None})
                self.flags.recomputed_last_message = {'details': None, 'timestamp': None}
        if self.is_thread:
            thread_channel_doc = frappe.get_doc('Raven Channel', self.name)
            thread_channel_doc.delete(ignore_permissions=True)
        is_pinned = frappe.get_all('Raven Pinned Messages', {'message_id': self.name, 'parent': self.channel_id})
        if is_pinned:
            channel_doc = frappe.get_doc('Raven Channel', self.channel_id)
            pinned_row = None
            for pinned_message in channel_doc.pinned_messages:
                if pinned_message.message_id == self.name:
                    pinned_row = pinned_message
                    break
            if pinned_row:
                channel_doc.remove(pinned_row)
                channel_doc.save()


class PersonalReferenceMixin:
    def before_validate(self):
        subjects.guard_reference_document(self)
        method=getattr(super(),'before_validate',None)
        if callable(method):return method()

    def notify_update(self):
        if not notify(self):return super().notify_update()


class PersonalMentionMixin(PersonalReferenceMixin):
    @staticmethod
    def get_list(query):return query.where(queries.criterion('Raven Mention',frappe.qb.DocType('Raven Mention')))


class PersonalReactionMixin(PersonalReferenceMixin):
    @staticmethod
    def get_list(query):return query.where(queries.criterion('Raven Message Reaction',frappe.qb.DocType('Raven Message Reaction')))


class PersonalPinMixin(PersonalReferenceMixin):
    @staticmethod
    def get_list(query):return query.where(queries.criterion('Raven Pinned Messages',frappe.qb.DocType('Raven Pinned Messages')))


class PersonalLinkMixin(PersonalReferenceMixin):
    @staticmethod
    def get_list(query):return query.where(queries.criterion('Raven Message Links',frappe.qb.DocType('Raven Message Links')))
