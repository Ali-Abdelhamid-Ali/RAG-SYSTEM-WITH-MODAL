# مرجع endpoints للـstandalone bridge

هذا inventory مبني من decorators/signatures وreturn branches الفعلية في candidate
`bridge-modular-ready-20261015` فوق الأساس
`c5f3aeef5e1d008bdada2f5fe6727512293340a1`، وليس نقلًا لبيانات تشغيل.
النسخة الآلية `endpoint_contracts.json` تُختبر مقابل AST للمصدر حتى لا يتغير
endpoint أو input دون تحديث المرجع. عدد whitelisted callables هنا **43**؛
هذا عدد bridge، ولا يساوي عدد عمليات FastAPI الخارجية أو method URLs بالمحاكي.

الاستدعاء القياسي `/api/method/<dotted endpoint>`؛ كل endpoint أدناه POST بحسب
المصدر. Frappe يغلف JSON return في `message`، بينما `lms_file` binary download.
`allow_guest=true` لا يعني public data: signed purpose/owner/site/channel/replay
policy لازمة، ثم pilot وnative ownership. endpoints session لا تقبل browser owner
claim؛ session/CSRF والـnative records هي مصدر الهوية. تعطيل bridge يمنع callbacks.

المفاتيح direct_return_keys في JSON مؤشرات لفروع الإرجاع وليست JSON Schema كاملة.
الـproxy methods تعيد response الخدمة الخارجية دون اختراع schema أخرى؛ موضع helper
في source هو المرجع لتلك delegation، ويجب أن يطابق backend المعتمد. LMS shapes
والحدود مثبتة بـ`LMS_READ_CONTRACT_VERSION=lms-read-v1` وconstants/parser في
`lms_read.py` واختبارات LMS contract في المستودع. Native source/image/history
shapes مثبتة في `native_reader.py` واختباراته. لا يُدّعى دعم المحاكي لكل هذه الطرق؛
راجع endpoint matrix للمحاكي الفعلي وتقرير tests الخاص به منفصلًا.

## `raven_chat_bridge.events.deliver_job_result`

المصدر: `raven_chat_bridge/events.py:250`؛ HTTP `POST`؛ allow_guest=`true`.

المدخل:

```python
*, job_id: str | None=None, owner_user_id: str | None=None, channel_id: str | None=None, question_message_id: str | None=None, source_revision: int=0, reply_message_id: str | None=None, reply: str | None=None, question_digest: str | None=None
```

المخرج: dict؛ مفاتيح إرجاع محتملة حسب الفرع: job_id، raven_reply_message_id، status.

الحماية: signed result-write: exact owner/channel/job/revision/digest.

pilot: bound وexact native scope؛ LMS course server-side للمحتوى.

## `raven_chat_bridge.events.get_chat_history`

المصدر: `raven_chat_bridge/events.py:307`؛ HTTP `POST`؛ allow_guest=`false`.

المدخل:

```python
channel_id: str, before: str | None=None, limit: int=30
```

المخرج: dict الموثق من خدمة history عبر _canonical_chat_json؛ لا يضيف bridge schema جديدًا.

الحماية: Frappe session + CSRF للـPOST + live student/native ownership؛ owner من الخادم.

pilot: bound وexact native scope؛ LMS course server-side للمحتوى.

## `raven_chat_bridge.events.rename_chat`

المصدر: `raven_chat_bridge/events.py:330`؛ HTTP `POST`؛ allow_guest=`false`.

المدخل:

```python
channel_id: str, title: str
```

المخرج: dict تأكيد rename من الخدمة الخارجية.

الحماية: Frappe session + CSRF للـPOST + live student/native ownership؛ owner من الخادم.

pilot: bound وexact native scope؛ LMS course server-side للمحتوى.

## `raven_chat_bridge.events.set_message_feedback`

المصدر: `raven_chat_bridge/events.py:342`؛ HTTP `POST`؛ allow_guest=`false`.

المدخل:

```python
channel_id: str, message_id: str, feedback: str | None=None, reason_code: str | None=None, detail: str | None=None, suggested_answer: str | None=None
```

المخرج: dict receipt feedback من الخدمة الخارجية.

الحماية: Frappe session + CSRF للـPOST + live student/native ownership؛ owner من الخادم.

pilot: bound وexact native scope؛ LMS course server-side للمحتوى.

## `raven_chat_bridge.events.record_chat_event`

المصدر: `raven_chat_bridge/events.py:389`؛ HTTP `POST`؛ allow_guest=`false`.

المدخل:

```python
channel_id: str, ui_session_id: str, event_id: str, event_type: str
```

المخرج: dict receipt event من الخدمة الخارجية.

الحماية: Frappe session + CSRF للـPOST + live student/native ownership؛ owner من الخادم.

pilot: bound وexact native scope؛ LMS course server-side للمحتوى.

## `raven_chat_bridge.events.approve_memory_fact`

المصدر: `raven_chat_bridge/events.py:407`؛ HTTP `POST`؛ allow_guest=`false`.

المدخل:

```python
channel_id: str, source_message_id: str, fact: str | None=None, kind: str='preference'
```

المخرج: dict receipt memory approval من الخدمة الخارجية.

الحماية: Frappe session + CSRF للـPOST + live student/native ownership؛ owner من الخادم.

pilot: bound وexact native scope؛ LMS course server-side للمحتوى.

## `raven_chat_bridge.events.forget_memory_fact`

المصدر: `raven_chat_bridge/events.py:429`؛ HTTP `POST`؛ allow_guest=`false`.

المدخل:

```python
channel_id: str, fact_id: str
```

المخرج: dict receipt forget من الخدمة الخارجية.

الحماية: Frappe session + CSRF للـPOST + live student/native ownership؛ owner من الخادم.

pilot: bound وexact native scope؛ LMS course server-side للمحتوى.

## `raven_chat_bridge.events.handoff_status`

المصدر: `raven_chat_bridge/events.py:439`؛ HTTP `POST`؛ allow_guest=`false`.

المدخل:

```python
channel_id: str, question_message_id: str
```

المخرج: dict؛ مفاتيح إرجاع محتملة حسب الفرع: attempts، job_id، status.

الحماية: Frappe session + CSRF للـPOST + live student/native ownership؛ owner من الخادم.

pilot: bound وexact native scope؛ LMS course server-side للمحتوى.

## `raven_chat_bridge.events.library_citations`

المصدر: `raven_chat_bridge/events.py:483`؛ HTTP `POST`؛ allow_guest=`false`.

المدخل:

```python
channel_id: str, question_message_id: str
```

المخرج: dict؛ مفاتيح إرجاع محتملة حسب الفرع: citations.

الحماية: Frappe session + CSRF للـPOST + live student/native ownership؛ owner من الخادم.

pilot: bound وexact native scope؛ LMS course server-side للمحتوى.

## `raven_chat_bridge.events.library_citation_capability`

المصدر: `raven_chat_bridge/events.py:549`؛ HTTP `POST`؛ allow_guest=`false`.

المدخل:

```python
channel_id: str
```

المخرج: dict؛ مفاتيح إرجاع محتملة حسب الفرع: managed.

الحماية: Frappe session + CSRF للـPOST + live student/native ownership؛ owner من الخادم.

pilot: bound وexact native scope؛ LMS course server-side للمحتوى.

## `raven_chat_bridge.events.library_citations_for_reply`

المصدر: `raven_chat_bridge/events.py:565`؛ HTTP `POST`؛ allow_guest=`false`.

المدخل:

```python
channel_id: str, reply_message_id: str
```

المخرج: dict؛ مفاتيح إرجاع محتملة حسب الفرع: citations، state.

الحماية: Frappe session + CSRF للـPOST + live student/native ownership؛ owner من الخادم.

pilot: bound وexact native scope؛ LMS course server-side للمحتوى.

## `raven_chat_bridge.events.library_relevance_for_reply`

المصدر: `raven_chat_bridge/events.py:646`؛ HTTP `POST`؛ allow_guest=`false`.

المدخل:

```python
channel_id: str, reply_message_id: str
```

المخرج: dict؛ مفاتيح إرجاع محتملة حسب الفرع: sources، state.

الحماية: Frappe session + CSRF للـPOST + live student/native ownership؛ owner من الخادم.

pilot: bound وexact native scope؛ LMS course server-side للمحتوى.

## `raven_chat_bridge.events.answer_completion_for_reply`

المصدر: `raven_chat_bridge/events.py:705`؛ HTTP `POST`؛ allow_guest=`false`.

المدخل:

```python
channel_id: str, reply_message_id: str
```

المخرج: dict؛ مفاتيح إرجاع محتملة حسب الفرع: state، terminal.

الحماية: Frappe session + CSRF للـPOST + live student/native ownership؛ owner من الخادم.

pilot: bound وexact native scope؛ LMS course server-side للمحتوى.

## `raven_chat_bridge.events.get_assistant_panel`

المصدر: `raven_chat_bridge/events.py:761`؛ HTTP `POST`؛ allow_guest=`false`.

المدخل:

```python
channel_id: str
```

المخرج: dict؛ مفاتيح إرجاع محتملة حسب الفرع: chat، facts، handoffs، initial_library_chat، library_course_ref، library_selection، managed.

الحماية: Frappe session + CSRF للـPOST + live student/native ownership؛ owner من الخادم.

pilot: bound وexact native scope؛ LMS course server-side للمحتوى.

## `raven_chat_bridge.events.cancel_uncertain_handoff`

المصدر: `raven_chat_bridge/events.py:892`؛ HTTP `POST`؛ allow_guest=`false`.

المدخل:

```python
channel_id: str, question_message_id: str
```

المخرج: dict cancel/status receipt من الخدمة الخارجية.

الحماية: Frappe session + CSRF للـPOST + live student/native ownership؛ owner من الخادم.

pilot: bound وexact native scope؛ LMS course server-side للمحتوى.

## `raven_chat_bridge.library_actions.library_tree`

المصدر: `raven_chat_bridge/library_actions.py:39`؛ HTTP `POST`؛ allow_guest=`false`.

المدخل:

```python
channel_id: str, course_ref: str | None=None
```

المخرج: dict tree من /v1/data/library/tree بعد owner authorization.

الحماية: Frappe session + CSRF للـPOST + live student/native ownership؛ owner من الخادم.

pilot: مرفوض صراحة في pilot.

## `raven_chat_bridge.library_actions.library_private_files`

المصدر: `raven_chat_bridge/library_actions.py:48`؛ HTTP `POST`؛ allow_guest=`false`.

المدخل:

```python
channel_id: str, course_ref: str, cursor: str | None=None, limit: int=50
```

المخرج: dict page من /v1/data/my-files، cursor/limit يعاد التحقق منهما بالخدمة.

الحماية: Frappe session + CSRF للـPOST + live student/native ownership؛ owner من الخادم.

pilot: مرفوض صراحة في pilot.

## `raven_chat_bridge.library_actions.stage_private_library_file`

المصدر: `raven_chat_bridge/library_actions.py:66`؛ HTTP `POST`؛ allow_guest=`false`.

المدخل:

```python
channel_id: str, source_message_id: str, course_ref: str
```

المخرج: dict staging/job receipt من POST /v1/data/documents؛ multipart server-derived file bytes.

الحماية: Frappe session + CSRF للـPOST + live student/native ownership؛ owner من الخادم.

pilot: مرفوض صراحة في pilot.

## `raven_chat_bridge.library_actions.library_job_status`

المصدر: `raven_chat_bridge/library_actions.py:99`؛ HTTP `POST`؛ allow_guest=`false`.

المدخل:

```python
channel_id: str, job_id: str
```

المخرج: dict process status من /v1/processes/{job_id}.

الحماية: Frappe session + CSRF للـPOST + live student/native ownership؛ owner من الخادم.

pilot: مرفوض صراحة في pilot.

## `raven_chat_bridge.library_actions.delete_private_library_file`

المصدر: `raven_chat_bridge/library_actions.py:108`؛ HTTP `POST`؛ allow_guest=`false`.

المدخل:

```python
channel_id: str, resource_id: str
```

المخرج: dict deletion receipt من DELETE /v1/data/my-files/{resource_id}.

الحماية: Frappe session + CSRF للـPOST + live student/native ownership؛ owner من الخادم.

pilot: مرفوض صراحة في pilot.

## `raven_chat_bridge.library_selection.prepare_library_selection`

المصدر: `raven_chat_bridge/library_selection.py:42`؛ HTTP `POST`؛ allow_guest=`false`.

المدخل:

```python
channel_id: str, client_id: str, course_ref: str | None=None, chapter_refs: object=None, private_resource_ids: object=None, courses: object=None
```

المخرج: dict؛ مفاتيح إرجاع محتملة حسب الفرع: channel_id، client_id، selection، selection_token.

الحماية: Frappe session + CSRF للـPOST + live student/native ownership؛ owner من الخادم.

pilot: bound وexact native scope؛ LMS course server-side للمحتوى.

## `raven_chat_bridge.library_selection.save_library_selection`

المصدر: `raven_chat_bridge/library_selection.py:77`؛ HTTP `POST`؛ allow_guest=`false`.

المدخل:

```python
channel_id: str, courses: object
```

المخرج: dict؛ مفاتيح إرجاع محتملة حسب الفرع: selection.

الحماية: Frappe session + CSRF للـPOST + live student/native ownership؛ owner من الخادم.

pilot: bound وexact native scope؛ LMS course server-side للمحتوى.

## `raven_chat_bridge.lms_entry.open_assistant`

المصدر: `raven_chat_bridge/lms_entry.py:52`؛ HTTP `POST`؛ allow_guest=`false`.

المدخل:

```python
course: str | None=None
```

المخرج: ensure_assistant + library_selection؛ assistant_auth_path عند browser-auth opt-in بعد bootstrap فقط.

الحماية: Frappe session + CSRF للـPOST + live student/native ownership؛ owner من الخادم.

pilot: discovery/bootstrap/bound بحسب gates؛ bootstrap بلا auth-start أو chat egress.

## `raven_chat_bridge.lms_read.lms_catalog`

المصدر: `raven_chat_bridge/lms_read.py:155`؛ HTTP `POST`؛ allow_guest=`true`.

المدخل:

```python
*, owner_user_id: str, cursor: str | None=None, limit: int | None=None
```

المخرج: LmsCatalogPage: contract_version، items من LmsCatalogNode، next_cursor؛ lms-read-v1.

الحماية: signed native-read: exact owner/channel claims؛ service principal للمقرر.

pilot: bound وexact native scope؛ LMS course server-side للمحتوى.

## `raven_chat_bridge.lms_read.lms_lesson_content`

المصدر: `raven_chat_bridge/lms_read.py:190`؛ HTTP `POST`؛ allow_guest=`true`.

المدخل:

```python
*, owner_user_id: str, lesson: str, digest_file: str | None=None
```

المخرج: LmsLessonContent: contract_version، lesson/course/chapter/modified، body_html/body_format/body_digest، attachments؛ lms-read-v1.

الحماية: signed native-read: exact owner/channel claims؛ service principal للمقرر.

pilot: bound وexact native scope؛ LMS course server-side للمحتوى.

## `raven_chat_bridge.lms_read.lms_file`

المصدر: `raven_chat_bridge/lms_read.py:215`؛ HTTP `POST`؛ allow_guest=`true`.

المدخل:

```python
*, owner_user_id: str, file: str, offset: int, length: int, expected_digest: str, expected_size: int
```

المخرج: binary download: filename=lms-file.bin، application/octet-stream، filecontent bytes؛ ليس JSON body.

الحماية: signed native-read: exact owner/channel claims؛ service principal للمقرر.

pilot: bound وexact native scope؛ LMS course server-side للمحتوى.

## `raven_chat_bridge.native_reader.resolve_native_source`

المصدر: `raven_chat_bridge/native_reader.py:47`؛ HTTP `POST`؛ allow_guest=`true`.

المدخل:

```python
*, owner_user_id: str, channel_id: str, message_id: str, expected_role: str
```

المخرج: NativeSource payload من _payload؛ identity/site/channel/message/revision/role/text وتوقيت المصدر.

الحماية: signed native-read: exact owner/channel؛ identity owner-only.

pilot: bound وexact native scope؛ LMS course server-side للمحتوى.

## `raven_chat_bridge.native_reader.resolve_native_image_reference`

المصدر: `raven_chat_bridge/native_reader.py:65`؛ HTTP `POST`؛ allow_guest=`true`.

المدخل:

```python
*, owner_user_id: str, channel_id: str, question_message_id: str, question_source_revision: int, attachment_id: str
```

المخرج: dict؛ مفاتيح إرجاع محتملة حسب الفرع: attachment.

الحماية: signed native-read: exact owner/channel؛ identity owner-only.

pilot: bound وexact native scope؛ LMS course server-side للمحتوى.

## `raven_chat_bridge.native_reader.read_native_image`

المصدر: `raven_chat_bridge/native_reader.py:89`؛ HTTP `POST`؛ allow_guest=`true`.

المدخل:

```python
*, owner_user_id: str, channel_id: str, question_message_id: str, question_source_revision: int, attachment_id: str, server_handle: str, media_type: str, byte_size: int, sha256: str
```

المخرج: dict؛ مفاتيح إرجاع محتملة حسب الفرع: attachment، content_base64.

الحماية: signed native-read: exact owner/channel؛ identity owner-only.

pilot: bound وexact native scope؛ LMS course server-side للمحتوى.

## `raven_chat_bridge.native_reader.native_history_window`

المصدر: `raven_chat_bridge/native_reader.py:122`؛ HTTP `POST`؛ allow_guest=`true`.

المدخل:

```python
*, owner_user_id: str, channel_id: str, message_id: str, expected_final_role: str, limit: int
```

المخرج: dict؛ مفاتيح إرجاع محتملة حسب الفرع: has_more_before، sources.

الحماية: signed native-read: exact owner/channel؛ identity owner-only.

pilot: bound وexact native scope؛ LMS course server-side للمحتوى.

## `raven_chat_bridge.native_reader.native_conversation`

المصدر: `raven_chat_bridge/native_reader.py:156`؛ HTTP `POST`؛ allow_guest=`true`.

المدخل:

```python
*, owner_user_id: str, channel_id: str
```

المخرج: dict؛ مفاتيح إرجاع محتملة حسب الفرع: assigned_bot_id، conversation_channel_id، created_at، last_activity_at، last_activity_is_creation_fallback، owner_user_id، site.

الحماية: signed native-read: exact owner/channel؛ identity owner-only.

pilot: bound وexact native scope؛ LMS course server-side للمحتوى.

## `raven_chat_bridge.native_reader.native_history_page`

المصدر: `raven_chat_bridge/native_reader.py:183`؛ HTTP `POST`؛ allow_guest=`true`.

المدخل:

```python
*, owner_user_id: str, channel_id: str, before_timestamp: str | None=None, before_message_id: str | None=None, limit: int=30
```

المخرج: dict؛ مفاتيح إرجاع محتملة حسب الفرع: has_more، sources.

الحماية: signed native-read: exact owner/channel؛ identity owner-only.

pilot: bound وexact native scope؛ LMS course server-side للمحتوى.

## `raven_chat_bridge.native_reader.library_identity`

المصدر: `raven_chat_bridge/native_reader.py:214`؛ HTTP `POST`؛ allow_guest=`true`.

المدخل:

```python
*, owner_user_id: str
```

المخرج: dict؛ مفاتيح إرجاع محتملة حسب الفرع: course_source_ids، enabled، has_student_record، lms_course_ids، owner_user_id، program، roles.

الحماية: signed native-read: exact owner/channel؛ identity owner-only.

pilot: discovery identity-only؛ bound يعود LMS course المحدد فقط.

## `raven_chat_bridge.provisioning.ensure_assistant`

المصدر: `raven_chat_bridge/provisioning.py:406`؛ HTTP `POST`؛ allow_guest=`false`.

المدخل:

```python

```

المخرج: bot_name، raven_user، parent_channel_id، raven_path؛ pilot_bootstrap_receipt في pilot فقط.

الحماية: Frappe session + CSRF للـPOST + live student/native ownership؛ owner من الخادم.

pilot: discovery/bootstrap/bound بحسب gates؛ bootstrap بلا auth-start أو chat egress.

## `raven_chat_bridge.stream_adapter.subscribe_active_streams`

المصدر: `raven_chat_bridge/stream_adapter.py:130`؛ HTTP `POST`؛ allow_guest=`false`.

المدخل:

```python
channel_id: str
```

المخرج: dict؛ مفاتيح إرجاع محتملة حسب الفرع: job_ids، status.

الحماية: Frappe session + CSRF للـPOST + live student/native ownership؛ owner من الخادم.

pilot: مرفوض صراحة في pilot.

## `raven_chat_bridge.ui_actions.approve_memory_fact_from_action`

المصدر: `raven_chat_bridge/ui_actions.py:54`؛ HTTP `POST`؛ allow_guest=`false`.

المدخل:

```python
source_message_id: str, kind: str='preference'
```

المخرج: نفس receipt events.approve_memory_fact بعد native source-owner resolution.

الحماية: Frappe session + CSRF للـPOST + live student/native ownership؛ owner من الخادم.

pilot: bound وexact native scope؛ LMS course server-side للمحتوى.

## `raven_chat_bridge.ui_actions.set_message_feedback_from_action`

المصدر: `raven_chat_bridge/ui_actions.py:61`؛ HTTP `POST`؛ allow_guest=`false`.

المدخل:

```python
source_message_id: str, feedback: str | None=None
```

المخرج: نفس receipt events.set_message_feedback بعد native source-owner resolution.

الحماية: Frappe session + CSRF للـPOST + live student/native ownership؛ owner من الخادم.

pilot: bound وexact native scope؛ LMS course server-side للمحتوى.

## `raven_chat_bridge.ui_actions.handoff_status_from_action`

المصدر: `raven_chat_bridge/ui_actions.py:71`؛ HTTP `POST`؛ allow_guest=`false`.

المدخل:

```python
source_message_id: str
```

المخرج: dict؛ مفاتيح إرجاع محتملة حسب الفرع: message.

الحماية: Frappe session + CSRF للـPOST + live student/native ownership؛ owner من الخادم.

pilot: bound وexact native scope؛ LMS course server-side للمحتوى.

## browser auth الخارجي وطرق غير HTTP

`browser_auth.py` لا يضيف whitelisted token endpoint؛ هو asset inclusion hook وfixed
local start-path helper. browser `/auth/session/start/refresh/logout` و`/v1/context`
و`/v1/jobs/status` endpoints خارجية موثقة في ARCHITECTURE وتعيد raw JSON لا Frappe
wrapper. authority للمستخدم من opaque bearer بالخدمة، لا request owner parameter.

`events.call_chat_service` وreconcile وLMS notice/identity-retirement workers ليست
whitelisted browser APIs؛ تُستدعى عبر trusted scheduler/queue مع إعادة gates قبل
egress. provisioning lifecycle/fixtures ليست واجهة طالب جديدة. pilot يعطل notices
وidentity-retirement egress وprivate library actions وstream relay صراحة. لا تُستعمل
worker callable أو lifecycle hook كطريق لتجاوز session أو signed HTTP boundary.

## compatibility privacy override

`raven.api.raven_message.send_message_with_attachments` يُوجّه عبر Frappe
`override_whitelisted_methods` إلى
`raven_chat_bridge.raven_message_guard.send_message_with_attachments`؛ هذا callable
الإضافي يجعل inventory الحالي43، مع حفظ signatures الـ38 الأصلية.

المدخل مطابق للـpinned native composer:

```python
channel_id: str, content: str | None = None, files: list[dict] | str | None = None,
client_id: str | None = None, is_reply: bool = False, linked_message: str | None = None,
send_silently: bool = False, link_doctype: str | None = None, link_document: str | None = None
```

المخرج native list[Raven Message] كما هو، وليس schema/token جديدًا. managed batches
تُفحصmetadata-only بكلصفوفclient_id وعبرactualchannel، ثم owner/session وrequested
channel وnative read/membership وcanonicalownbot/parent/thread. mixed أوcrossowner
يرفض قبلnativecontentread. guardيبقىحتىdispatchdisabled؛ unmanagednativebehavior
لم يُغيّر. post-delegate metadata/returned-doc checks ترفضrace قبلserialization؛
فيracewindowقديحملnativecallcontentداخليًا قبلpostcheck، ولايرجع للعميل. الاختبار
يشغّلpinnedfunctionexcerpt معfakeORM، وليسliveACL أوuniversitypenetrationtest.


## حصر ظهور المساعد الخاص: العقود الأربعة المضافة

المصدر `raven_chat_bridge/managed_visibility.py`؛ العقود الآلية الدقيقة في `endpoint_contracts.json` (43 callable). كل المسارات تتطلب session؛ لا owner من العميل.

| المسار | المدخل | الناتج | بديل native الضيق |
|---|---|---|---|
| `get_user_list` | لا شيء | قائمة جديدة؛ own managed bot والبشر وordinary bots | `raven.api.raven_users.get_list` |
| `get_all_channels` | `hide_archived=True` bool/string | `{channels,dm_channels}` بعد حجب foreign managed | `raven.api.raven_channel.get_all_channels` |
| `get_channels` | `hide_archived=False` bool/string | قائمة قنوات filtered | `raven.api.raven_channel.get_channels` |
| `create_direct_message_channel` | `user_id:str`؛ POST | native channel ID؛ reject foreign قبل delegate، وbound returned ID مثبت | `raven.api.raven_channel.create_direct_message_channel` |

الـprefix لكل callable في الجدول هو `raven_chat_bridge.managed_visibility.`. لا تغيير في IDs أو نقل ملكية أو حذف legacy DMs. visibility مستقلة عن dispatch enabled. الاستثناء الإداري الموثق Administrator/System Manager؛ لا وعد بإخفاء البيانات عن مسؤولي الخادم. فشل تصنيف metadata، ومنها race بين native cached user list وBot metadata، يرفض الطلب مؤقتًا بدل fallback قد يكشف هوية.


تحديث mvp-0.0.2: قراءة LMS تطبق عازل `eye_college.demo.isolation.record_is_demo` الأصلي عند تثبيت التطبيق، بما يشمل روابط Education Course. ينطبق على الكتالوج والمحتوى والملفات وهوية التسجيل والتفويض، مع رفض فشل العازل أو نتيجته المشوهة. تبقى مواقع LMS العادية مدعومة.

يقبل `lms_lesson_content` معامل `digest_file` الاختياري لإعطاء ملف مدرج أولوية داخل ميزانية SHA-256 نفسها. يتطلب `lms_file` معاملَي `expected_digest` و`expected_size` لكل نطاق؛ يقرأ الملف المحدود كاملًا ويلتقط النطاق في المرور نفسه على descriptor واحد ويثبت الحجم والبصمة وثبات stat قبل الرد. العميل يطلب manifest موجهًا عند غياب digest ويرفض التجميع المختلط.

قراءة الصور تختار File خاصًا مطابقًا للمالك ورسالة الصورة والرابط، وتفحص مساره الحقيقي داخل مجلد ملفات الموقع الخاصة وحجمه قبل القراءة المحدودة؛ لا تستخدم `File.get_content()`.
