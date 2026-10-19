"""Private immutable reverse bindings and monotonic index-bookkeeping CAS."""
import json
import re

import frappe

from raven_chat_bridge.doctype_guard import AssistantDocument
from raven_chat_bridge import full_sources as sources
from raven_chat_bridge import v21_models as models


class AssistantFullSource(AssistantDocument):
    def validate(self):
        super().validate()
        before = self.get_doc_before_save()
        if before:
            for key in ('site','alias','kind','native_name','parent_alias','native_course','native_lesson'):
                if self.get(key) != before.get(key):
                    raise frappe.PermissionError('Full source binding immutable')
            if self.resource_version < before.resource_version or self.catalog_generation < before.catalog_generation:
                raise frappe.PermissionError('Full source revision irreversible')
            allowed = {'observed':{'observed','pending'}, 'pending':{'pending','ready','withdrawn'},
                'ready':{'ready','withdrawn'}, 'withdrawn':{'withdrawn','pending'}}
            if self.state not in allowed.get(before.state,set()):
                raise frappe.PermissionError('Full source transition refused')
            if before.state == 'withdrawn' and self.state == 'pending':
                if not before.withdrawal_ack or not before.pending_json or self.resource_version != before.resource_version + 1:
                    raise frappe.PermissionError('Full source withdrawal acknowledgement required')
        if (self.site != sources.config.site() or self.name != self.alias
                or self.alias != sources.alias(self.kind,self.native_name,self.parent_alias or '')
                or not re.fullmatch('[0-9a-f]{64}',self.source_digest)):
            raise frappe.PermissionError('Full source reverse binding refused')
        for name in ('resource_version','catalog_generation','indexed_version'):
            value=self.get(name)
            if type(value) is not int or not 0 <= value < 2**63:
                raise frappe.PermissionError('Full source revision invalid')
        if self.resource_version < 1 or self.catalog_generation < 1 or self.indexed_version > self.resource_version:
            raise frappe.PermissionError('Full source revision invalid')
        if self.resource_json:
            resource=models.AcademicResource.model_validate_json(self.resource_json)
            models.Taxonomy.model_validate_json(self.taxonomy_json)
            if (resource.resource_id,resource.resource_version,resource.site) != (self.alias,self.resource_version,self.site):
                raise frappe.PermissionError('Full source resource binding refused')
            if (resource.course_id != sources.alias('course',self.native_course)
                    or resource.lesson_id != self.parent_alias
                    or self.parent_alias != sources.alias('lesson',self.native_lesson)
                    or (self.kind=='pdf' and resource.native_file_id != sources.alias('file',self.native_name))
                    or (self.kind=='text' and self.native_name != self.native_lesson)):
                raise frappe.PermissionError('Full source ancestry binding refused')
            if resource.catalog_generation > self.catalog_generation or (self.state != 'withdrawn' and resource.catalog_generation != self.catalog_generation):
                raise frappe.PermissionError('Full source generation refused')
            if (self.kind == 'text') != (resource.source_kind == 'native-lesson-text') or self.kind not in {'text','pdf'}:
                raise frappe.PermissionError('Full source variant refused')
        elif self.state != 'observed':
            raise frappe.PermissionError('Full source original metadata missing')
        if self.state == 'ready' and self.indexed_version != self.resource_version:
            raise frappe.PermissionError('Full source not indexed')
        if self.pending_json:
            pending=json.loads(self.pending_json)
            if set(pending) != {'fingerprint','descriptor'} or self.state != 'withdrawn':
                raise frappe.PermissionError('Full source pending binding refused')
            models.AcademicResource.model_validate(pending['descriptor']['resource'])
            models.Taxonomy.model_validate(pending['descriptor']['taxonomy'])
