# عقود Backend وFastAPI والربط مع Raven — 2026-10-16

هذه وثيقة مصدر المرشح `m13-fastapi-modal-20261016` المبني على `c5f3aeef5e1d008bdada2f5fe6727512293340a1`، مع تغييرات browser consumer وتصحيح grounding R2 المحلي. لا تصف runtime الجامعة ولا تثبت اكتمال OAuth أو Chrome أو Socket.IO على نسخ التطبيقات المستهدفة. بعض المسارات لا تُركّب إلا عند تفعيل composition وإعداد تبعياتها؛ وجود route في المصدر ليس إتاحة عامة أو دعمًا من المحاكي. لا أسرار أو عناوين بنية خاصة هنا.

## حدود النظام ومسارات التنفيذ

`raven_chat_bridge` تطبيق Frappe مستقل ذو modular monolith: facades عامة ثابتة → حراس الهوية/القناة/المصدر → وحدات provisioning أو readers أو events أو library. لا يصدر browser token، ولا ينفذ inference، ولا يحتاج GPU. إعداد `dispatch_mode=browser` يعطل إرسال السؤال الخفي من hooks والـqueued workers وreconcile؛ legacy server mode يبقى مسارًا منفصلًا.

المتصفح داخل مساعده الخاص → `/assistant-api/auth/*` عبر TLS → native Frappe OAuth/PKCE ثم current signed native context → opaque Bearer في ذاكرة JS فقط → `/assistant-api/v1/jobs` بمعرّفات المصدر → trusted bridge envelope يعيد النص والاختيار المحفوظ وimage IDs → shared `accept_native_job` → MariaDB durable acceptance → signed RESULT_WRITE ack مع CAS → dispatcher/retrieval → gateway → Modal → persistence → signed callback إلى Raven. لا ServicePrincipal مزيف ولا self-HTTP. ملكية المصدر والـACL تُعاد قراءتها؛ URL أو display name لا يمنحان تفويضًا.

رفع PDF الخاص يبدأ من مرفق Raven موثوق؛ browser يرسل source ID فقط. backend يثبت File/source/owner/channel/private/PDF ويقرأ bytes بحدود ودليل digest ثم يعيد التفويض قبل stage/publish. library-worker يستخرج النص ويجزئه ويفهرسه؛ السؤال يسترجع الإصدار المنشور ولا يعيد embedding للمستند عند كل سؤال. قبول notice يعني جدولة sync وليس استيعاب PDF أو إثبات صحة الإجابة.

## 1. عقود المتصفح — 16 route

المسارات التالية داخل subapp تحت prefix المشغّل (افتراضيًا `/assistant-api`). `app.mount(settings.prefix, ...)` هو العقد الحالي: يجب أن يحافظ proxy على مسار mount أو يضبط ASGI `root_path` بما يطابقه؛ لا يُفترض أن strip-prefix عشوائي يعمل. لا تخلط Bearer مع S2S. `/auth/*` يستعمل cookies المملوكة Secure/HttpOnly/Path=/ وCSRF للـPOST؛ cookies Frappe الأخرى تُتجاهل ولا تُستخدم للهوية. Bearer requests تضبط `credentials: omit` ويُرفض وجود Cookie. كل sensitive call يتحقق من session ثم live native context؛ library operations تستعمل fresh actor/course grants.

| Method/path النسبي | الغرض/auth | المدخلات المطلوبة وأنواعها | المخرجات | المصدر |
|---|---|---|---|---|
| `GET /auth/start` | بدء OAuth؛ same-origin fence | query اختياري thread:str موثوق بعد current context، لا owner/parent/returnURL | 303 إلى fixed provider authorize؛ transaction cookie | [scr/integrations/browser_auth/http.py:104](../../scr/integrations/browser_auth/http.py#L104) |
| `GET /auth/callback` | PKCE single-use transaction | query code:str,state:str؛ error/error_description اختياريان؛ transaction cookie | 303 إلى own Raven path مثبت؛ refresh cookie؛ لا tokens في URL | [scr/integrations/browser_auth/http.py:109](../../scr/integrations/browser_auth/http.py#L109) |
| `GET /auth/session` | حالة session الحالية | refresh cookie إن وجد؛ بلا Bearer | {authenticated:bool,csrf_token:str|null} | [scr/integrations/browser_auth/http.py:116](../../scr/integrations/browser_auth/http.py#L116) |
| `POST /auth/session` | mint access؛ refresh cookie+X-CSRF-Token | JSON {} فقط | {access_token:str,token_type:"Bearer",expires_in:int>0<=120} | [scr/integrations/browser_auth/http.py:124](../../scr/integrations/browser_auth/http.py#L124) |
| `POST /auth/refresh` | rotate refresh؛ cookie+CSRF | JSON {} فقط | نفس access envelope + rotating cookie | [scr/integrations/browser_auth/http.py:124](../../scr/integrations/browser_auth/http.py#L124) |
| `POST /auth/logout` | إبطال assistant family؛ cookie+CSRF | JSON {} فقط | {logged_out:true} ومسح cookie | [scr/integrations/browser_auth/http.py:124](../../scr/integrations/browser_auth/http.py#L124) |
| `GET /v1/context` | opaque Bearer + live context | بلا owner من browser | {schema_version:1,parent_channel:str,thread_channels:list[str]} | [scr/integrations/browser_auth/http.py:147](../../scr/integrations/browser_auth/http.py#L147) |
| `POST /v1/jobs/status` | Bearer؛ exact owner/source proof | job_id:str UUID | RavenJobStatusResponse | [scr/integrations/browser_auth/http.py:149](../../scr/integrations/browser_auth/http.py#L149) |
| `POST /v1/jobs` | Bearer؛ IDs-only shared acceptance | channel_id:str,question_message_id:str,source_revision:int | 202 RavenJobAccepted؛ ack بعد durable acceptance | [scr/integrations/browser_auth/http.py:153](../../scr/integrations/browser_auth/http.py#L153) |
| `POST /v1/jobs/pending` | Bearer؛ bounded native recovery | channel_id:str,cursor:str|null | {items:list,next_cursor:str|null} | [scr/integrations/browser_auth/http.py:157](../../scr/integrations/browser_auth/http.py#L157) |
| `POST /v1/library/tree` | Bearer + fresh library actor | channel_id:str | {items:list,preference:list|null,selection_unavailable:bool,private_upload_enabled:bool} | [scr/integrations/browser_auth/http.py:161](../../scr/integrations/browser_auth/http.py#L161) |
| `POST /v1/library/selection` | Bearer + canonical selection | channel_id:str,courses:list[NativeLibraryCourseSelection] ≤8؛ [] مسح صريح | {saved:true,courses:list} | [scr/integrations/browser_auth/http.py:165](../../scr/integrations/browser_auth/http.py#L165) |
| `POST /v1/library/attachments` | Bearer؛ own native attachment metadata | channel_id:str,cursor:str|null | {items:list,next_cursor:str|null}؛ IDs/filename/size فقط | [scr/integrations/browser_auth/http.py:169](../../scr/integrations/browser_auth/http.py#L169) |
| `POST /v1/library/private-files` | Bearer + own course grant | channel_id:str,course_ref:str | {items:list} ملفات المالك فقط؛ overflow رفض | [scr/integrations/browser_auth/http.py:173](../../scr/integrations/browser_auth/http.py#L173) |
| `POST /v1/library/pdf` | Bearer؛ private upload opt-in | channel_id:str,source_message_id:str,course_ref:str؛ لا bytes/URL | 202 {job_id,resource_id,version_id,status}:str | [scr/integrations/browser_auth/http.py:177](../../scr/integrations/browser_auth/http.py#L177) |
| `POST /v1/library/status` | Bearer؛ private owner/course/job | channel_id:str,job_id:str UUID | {job_id:str,resource_id:str,status:str} | [scr/integrations/browser_auth/http.py:181](../../scr/integrations/browser_auth/http.py#L181) |

أخطاء browser مشتركة من boundary: `401 {detail:unauthorized}`، `403 forbidden`، `404 not_found` عند HTTPException404، `422 invalid_request`، `429 rate_limited`، `503 upstream_unavailable/unavailable`؛ HTTPExceptions الأخرى تحتفظ status مع `request_rejected`. توجد no-store/Pragma/Referrer-Policy/nosniff لكل رد. تكرار own cookies/headers أو mixed credentials يُرفض، ولا تُعرض تفاصيل exception. logout assistant لا يعني logout Frappe؛ لا single logout دون upstream proof. provider token يُستعمل للتثبت ثم revoke؛ 400 ليس دليل revoke.

الـcontext حد64 thread مع overflow صريح؛ لا provision أو wildcard. pending/attachments cursors هي bounded IDs داخل طلبات S2S موقعة، ويُعاد التحقق من owner/channel والترتيب؛ ليست opaque cursors ذات توقيع تشفيري مستقل؛ لا يعتبر مرور context سابق تفويضًا دائمًا لقناة سُحب ACL منها. unknown thread تحت parent المثبت يسمح probe metadata واحد فقط قبل activation؛ peer/doctor routes خاملة. التفاصيل: [context](../../scr/integrations/browser_auth/context.py)، [handoff](../../scr/integrations/browser_auth/handoff.py)، [library](../../scr/integrations/library_browser.py)، [tenant/composition](../../scr/integrations/browser_auth/composition.py).

## 2. S2S وعمليات المكتبة والمحادثة والـgateway

كل صف أدناه مستخرج من decorator الفعلي وsignature؛ `[مطلوب]` يعني بلا Python default، أما `payload: Schema` فتفاصيل حقوله في ملحق schemas. `Request` وdependency principal ليست client fields ولذلك حُذفت من عمود المدخلات. `Form`/`File` = multipart، `Query` أو path parameter كما التوقيع. status المعروض نجاح افتراضي/مصرح به؛ `Response` قد يختار202 أو204 حسب نتيجة cleanup. الأخطاء في الجدول هي literals المعلنة أو المحلية فقط، وتُضاف إليها مصادقة/validation/error mapping أدناه؛ ليست وعدًا بأن جميع الأخطاء تحدث في كل فرع.

S2S يستخدم RFC9421 signed request مع purpose/site/owner/channel وbody digest وtimestamp/nonce/replay. توقيع خدمة لا يثبت وحده ملكية طالب؛ native evidence وcurrent actor وcourse checks مستقلة. مسارات الإدارة والـgateway ليست مداخل مباشرة للطلاب. [حارس الخدمة](../../scr/integrations/service_auth.py)، [عقد التوقيع](../../scr/shared/service_auth.py).

| Method/path | الغرض والتنفيذ | auth/purpose | المدخلات الفعلية | نجاح/response | أخطاء محلية أو معلنة | المصدر |
|---|---|---|---|---|---|---|
| `GET /v1/health/live` | `live` | تشغيلي؛ health لا يثبت قبولًا وظيفيًا | بلا payload | 200 / HealthResponse | انظر الأخطاء المشتركة | [scr/routes/base.py:23](../../scr/routes/base.py#L23) |
| `GET /v1/health/ready` | `ready` | تشغيلي؛ health لا يثبت قبولًا وظيفيًا | بلا payload | 200 / HealthResponse | انظر الأخطاء المشتركة | [scr/routes/base.py:28](../../scr/routes/base.py#L28) |
| `POST /v1/data/documents` | `submit_document` | S2S LIBRARY + current actor/course | file: Annotated[UploadFile, File(...)] [مطلوب]; course_ref: Annotated[str &#124; None, Form(max_length=255)] = None; chapter_ref: Annotated[str &#124; None, Form(max_length=255)] = None; title: Annotated[str &#124; None, Form(max_length=512)] = None; idempotency_key: Annotated[str &#124; None, Form(max_length=128)] = None | status.HTTP_202_ACCEPTED / JobAcceptedResponse | انظر الأخطاء المشتركة | [scr/routes/data.py:35](../../scr/routes/data.py#L35) |
| `GET /v1/data/library/tree` | `get_library_tree` | S2S LIBRARY + current actor/course | course_ref: str &#124; None = Query(default=None, min_length=1, max_length=255) | 200 / LibraryTreeResponse | انظر الأخطاء المشتركة | [scr/routes/data.py:79](../../scr/routes/data.py#L79) |
| `GET /v1/data/my-files` | `list_my_files` | S2S LIBRARY + current actor/course | cursor: str &#124; None = Query(default=None, max_length=512); limit: int = Query(default=50, ge=1, le=100); course_ref: str &#124; None = Query(default=None, max_length=255) | 200 / PrivateFileListResponse | انظر الأخطاء المشتركة | [scr/routes/data.py:109](../../scr/routes/data.py#L109) |
| `DELETE /v1/data/my-files/{file_id}` | `delete_my_file` | S2S LIBRARY + current actor/course | file_id: str [مطلوب] | status.HTTP_204_NO_CONTENT / Response | انظر الأخطاء المشتركة | [scr/routes/data.py:155](../../scr/routes/data.py#L155) |
| `POST /v1/admin/academic-resources` | `submit_academic_resource` | S2S LIBRARY_ADMIN + moderator actor | file: Annotated[UploadFile, File(...)] [مطلوب]; course_ref: Annotated[str &#124; None, Form(max_length=255)] = None; chapter_ref: Annotated[str &#124; None, Form(max_length=255)] = None; title: Annotated[str &#124; None, Form(max_length=512)] = None; idempotency_key: Annotated[str &#124; None, Form(max_length=128)] = None; resource_id: Annotated[str &#124; None, Form(max_length=64)] = None | status.HTTP_202_ACCEPTED / JobAcceptedResponse | انظر الأخطاء المشتركة | [scr/routes/project.py:46](../../scr/routes/project.py#L46) |
| `POST /v1/admin/academic-resources/web` | `submit_academic_web_resource` | S2S LIBRARY_ADMIN + moderator actor | payload: LibraryWebStageRequest [مطلوب] | status.HTTP_202_ACCEPTED / JobAcceptedResponse | انظر الأخطاء المشتركة | [scr/routes/project.py:91](../../scr/routes/project.py#L91) |
| `GET /v1/admin/academic-resources/tree` | `get_academic_tree` | S2S LIBRARY_ADMIN + moderator actor | course_ref: str &#124; None = Query(default=None, min_length=1, max_length=255) | 200 / LibraryTreeResponse | انظر الأخطاء المشتركة | [scr/routes/project.py:111](../../scr/routes/project.py#L111) |
| `POST /v1/admin/academic-resources/chapters` | `create_academic_chapter` | S2S LIBRARY_ADMIN + moderator actor | payload: LibraryChapterCreateRequest [مطلوب] | status.HTTP_201_CREATED / LibraryNodeResponse | انظر الأخطاء المشتركة | [scr/routes/project.py:128](../../scr/routes/project.py#L128) |
| `PATCH /v1/admin/academic-resources/nodes/{node_id}` | `rename_academic_node` | S2S LIBRARY_ADMIN + moderator actor | node_id: str [مطلوب]; payload: LibraryDisplayTitleRequest [مطلوب] | 200 / LibraryNodeResponse | انظر الأخطاء المشتركة | [scr/routes/project.py:146](../../scr/routes/project.py#L146) |
| `DELETE /v1/admin/academic-resources/nodes/{node_id}` | `delete_empty_academic_node` | S2S LIBRARY_ADMIN + moderator actor | node_id: str [مطلوب] | status.HTTP_204_NO_CONTENT / Response | انظر الأخطاء المشتركة | [scr/routes/project.py:163](../../scr/routes/project.py#L163) |
| `GET /v1/admin/academic-resources` | `list_academic_resources` | S2S LIBRARY_ADMIN + moderator actor | course_ref: str = Query(min_length=1, max_length=255) | 200 / LibraryResourceListResponse | انظر الأخطاء المشتركة | [scr/routes/project.py:177](../../scr/routes/project.py#L177) |
| `GET /v1/admin/academic-resources/{resource_id}/versions` | `list_academic_versions` | S2S LIBRARY_ADMIN + moderator actor | resource_id: str [مطلوب] | 200 / LibraryVersionListResponse | انظر الأخطاء المشتركة | [scr/routes/project.py:194](../../scr/routes/project.py#L194) |
| `GET /v1/admin/academic-resources/{resource_id}/versions/{version_id}/preview` | `preview_academic_version` | S2S LIBRARY_ADMIN + moderator actor | resource_id: str [مطلوب]; version_id: str [مطلوب]; limit: int = Query(default=4000, ge=1, le=16000) | 200 / LibraryVersionPreviewResponse | انظر الأخطاء المشتركة | [scr/routes/project.py:212](../../scr/routes/project.py#L212) |
| `PATCH /v1/admin/academic-resources/{resource_id}/publication` | `set_resource_publication` | S2S LIBRARY_ADMIN + moderator actor | resource_id: str [مطلوب]; payload: PublicationRequest [مطلوب] | 200 / AcademicResourceResponse | انظر الأخطاء المشتركة | [scr/routes/project.py:258](../../scr/routes/project.py#L258) |
| `DELETE /v1/admin/academic-resources/{resource_id}` | `delete_resource` | S2S LIBRARY_ADMIN + moderator actor | resource_id: str [مطلوب] | status.HTTP_204_NO_CONTENT / Response | انظر الأخطاء المشتركة | [scr/routes/project.py:303](../../scr/routes/project.py#L303) |
| `POST /v1/admin/academic-resources/{resource_id}/reindex` | `reindex_resource` | S2S LIBRARY_ADMIN + moderator actor | resource_id: str [مطلوب] | status.HTTP_202_ACCEPTED / JobAcceptedResponse | انظر الأخطاء المشتركة | [scr/routes/project.py:332](../../scr/routes/project.py#L332) |
| `GET /v1/processes/{job_id}` | `get_process` | S2S LIBRARY + current actor/course | job_id: str [مطلوب] | 200 / ProcessStatusResponse | انظر الأخطاء المشتركة | [scr/routes/process.py:23](../../scr/routes/process.py#L23) |
| `GET /v1/chats/{chat_id}` | `get_chat_header` | S2S CHAT_METADATA + native owner/channel | chat_id: UUID [مطلوب] | 200 / ChatHeaderResponse | 404, 503 | [scr/integrations/chat_api.py:81](../../scr/integrations/chat_api.py#L81) |
| `PATCH /v1/chats/{chat_id}` | `rename_chat` | S2S CHAT_METADATA + native owner/channel | chat_id: UUID [مطلوب]; payload: ChatTitlePatch [مطلوب] | 200 / ChatHeaderResponse | 404, 422, 503 | [scr/integrations/chat_api.py:117](../../scr/integrations/chat_api.py#L117) |
| `GET /v1/chats/{chat_id}/messages` | `list_chat_messages` | S2S CHAT_METADATA + native owner/channel | chat_id: UUID [مطلوب]; before: Annotated[str &#124; None, Query(max_length=HISTORY_CURSOR_MAX_LENGTH)] = None; limit: Annotated[int, Query(ge=1, le=100)] = 30 | 200 / ChatMessagePageResponse | 404, 422, 503 | [scr/integrations/chat_api.py:157](../../scr/integrations/chat_api.py#L157) |
| `POST /v1/chats/{chat_id}/events` | `record_chat_event` | S2S CHAT_METADATA + native owner/channel | chat_id: UUID [مطلوب]; payload: ChatEventPayload [مطلوب] | 200 / AnalyticsReceipt | 404, 409, 422, 429, 503 | [scr/integrations/chat_metadata_api.py:120](../../scr/integrations/chat_metadata_api.py#L120) |
| `PATCH /v1/chats/{chat_id}/messages/{message_id}/feedback` | `set_chat_message_feedback` | S2S CHAT_METADATA + native owner/channel | chat_id: UUID [مطلوب]; message_id: str [مطلوب]; payload: MessageFeedbackPayload [مطلوب] | 200 / AnalyticsReceipt | 404, 409, 422, 503 | [scr/integrations/chat_metadata_api.py:219](../../scr/integrations/chat_metadata_api.py#L219) |
| `GET /v1/chats/{chat_id}/memory/facts` | `list_facts` | S2S CHAT_METADATA + native owner/channel | chat_id: UUID [مطلوب] | 200 / MemoryFactListResponse | 404, 422, 503 | [scr/integrations/chat_memory_api.py:79](../../scr/integrations/chat_memory_api.py#L79) |
| `POST /v1/chats/{chat_id}/memory/facts` | `approve_fact` | S2S CHAT_METADATA + native owner/channel | chat_id: UUID [مطلوب]; payload: MemoryFactCreatePayload [مطلوب] | 200 / MemoryFactResponse | 404, 409, 422, 503 | [scr/integrations/chat_memory_api.py:123](../../scr/integrations/chat_memory_api.py#L123) |
| `DELETE /v1/chats/{chat_id}/memory/facts/{fact_id}` | `delete_fact` | S2S CHAT_METADATA + native owner/channel | chat_id: UUID [مطلوب]; fact_id: UUID [مطلوب] | 200 / MemoryFactDeletedResponse | 404, 503 | [scr/integrations/chat_memory_api.py:200](../../scr/integrations/chat_memory_api.py#L200) |
| `POST /v1/raven/jobs` | `mounted_raven_job` | S2S JOBS + owner/channel/source proof | payload: RavenJobRequest [مطلوب] | 202 / RavenJobAccepted | 404, 409 | [scr/integrations/raven_chat_service.py:2063](../../scr/integrations/raven_chat_service.py#L2063) |
| `POST /v1/raven/jobs/status` | `mounted_raven_job_status` | S2S JOBS + owner/channel/source proof | payload: RavenJobStatusRequest [مطلوب] | 200 / RavenJobStatusResponse | 404 | [scr/integrations/raven_chat_service.py:2256](../../scr/integrations/raven_chat_service.py#L2256) |
| `POST /v1/raven/jobs/citations` | `mounted_raven_job_citations` | S2S JOBS + owner/channel/source proof | payload: RavenJobStatusRequest [مطلوب] | 200 / RavenLibraryCitationsResponse | 404 | [scr/integrations/raven_chat_service.py:2283](../../scr/integrations/raven_chat_service.py#L2283) |
| `POST /v1/raven/jobs/citations/reply` | `mounted_raven_reply_citations` | S2S JOBS + owner/channel/source proof | payload: RavenReplyCitationsRequest [مطلوب] | 200 / RavenLibraryCitationsResponse | 404 | [scr/integrations/raven_chat_service.py:2309](../../scr/integrations/raven_chat_service.py#L2309) |
| `POST /v1/raven/jobs/relevance/reply` | `mounted_raven_reply_relevance` | S2S JOBS + owner/channel/source proof | payload: RavenReplyCitationsRequest [مطلوب] | 200 / RavenLibraryRelevanceResponse | 404 | [scr/integrations/raven_chat_service.py:2337](../../scr/integrations/raven_chat_service.py#L2337) |
| `POST /v1/raven/jobs/terminal/reply` | `mounted_raven_reply_terminal` | S2S JOBS + owner/channel/source proof | payload: RavenReplyCitationsRequest [مطلوب] | 200 / RavenReplyTerminalResponse | 404 | [scr/integrations/raven_chat_service.py:2359](../../scr/integrations/raven_chat_service.py#L2359) |
| `POST /v1/raven/jobs/cancel-uncertain` | `mounted_cancel_uncertain_job` | S2S JOBS + owner/channel/source proof | payload: RavenJobStatusRequest [مطلوب] | 200 / RavenCancelledResponse | 404, 409 | [scr/integrations/raven_chat_service.py:2391](../../scr/integrations/raven_chat_service.py#L2391) |
| `GET /v1/health/chat/live` | `mounted_live` | تشغيلي؛ health لا يثبت قبولًا وظيفيًا | بلا payload | 200 / RavenHealthResponse | انظر الأخطاء المشتركة | [scr/integrations/raven_chat_service.py:2419](../../scr/integrations/raven_chat_service.py#L2419) |
| `GET /v1/health/chat/ready` | `mounted_ready` | تشغيلي؛ health لا يثبت قبولًا وظيفيًا | بلا payload | 200 / RavenHealthResponse | 503 | [scr/integrations/raven_chat_service.py:2431](../../scr/integrations/raven_chat_service.py#L2431) |
| `PUT /v1/chats/{chat_id}/library-selection` | `set_chat_library_selection` | S2S CHAT_METADATA + native owner/channel | chat_id: UUID [مطلوب]; payload: ChatLibrarySelectionRequest [مطلوب] | 200 / ChatLibrarySelectionReceipt | 401, 403, 404, 409, 422, 503 | [scr/integrations/raven_chat_service.py:2515](../../scr/integrations/raven_chat_service.py#L2515) |
| `DELETE /v1/chats/{chat_id}/library-selection` | `clear_chat_library_selection` | S2S CHAT_METADATA + native owner/channel | chat_id: UUID [مطلوب] | 200 / ChatLibrarySelectionClearedReceipt | 401, 404, 422, 503 | [scr/integrations/raven_chat_service.py:2574](../../scr/integrations/raven_chat_service.py#L2574) |
| `POST /v1/admin/lms-sync/notify` | `notify_lms_change` | S2S LIBRARY_ADMIN + exact sync principal | notice: LmsSyncNotice [مطلوب] | 202 / JSONResponse | 403, 503 | [scr/integrations/lms_sync_api.py:129](../../scr/integrations/lms_sync_api.py#L129) |
| `GET /healthz` | `liveness` | تشغيلي داخلي؛ لا تنشره للطالب | بلا payload | 200 / dict[str, str] | انظر الأخطاء المشتركة | [scr/gpu_modal/gateway/app.py:1231](../../scr/gpu_modal/gateway/app.py#L1231) |
| `GET /readyz` | `readiness` | تشغيلي داخلي؛ لا تنشره للطالب | بلا payload | 200 / JSONResponse | انظر الأخطاء المشتركة | [scr/gpu_modal/gateway/app.py:1235](../../scr/gpu_modal/gateway/app.py#L1235) |
| `GET /metrics` | `metrics` | تشغيلي داخلي؛ لا تنشره للطالب | بلا payload | 200 / Response | انظر الأخطاء المشتركة | [scr/gpu_modal/gateway/app.py:1265](../../scr/gpu_modal/gateway/app.py#L1265) |
| `GET /health` | `health` | Gateway throttle/auth؛ داخلي فقط | بلا payload | 200 / dict[str, object] | انظر الأخطاء المشتركة | [scr/gpu_modal/gateway/app.py:1269](../../scr/gpu_modal/gateway/app.py#L1269) |
| `GET /v1/models` | `models` | Gateway throttle/auth؛ داخلي فقط | بلا payload | 200 / dict[str, object] | انظر الأخطاء المشتركة | [scr/gpu_modal/gateway/app.py:1280](../../scr/gpu_modal/gateway/app.py#L1280) |
| `POST /v1/chat/completions` | `chat_completions` | Gateway throttle/auth؛ داخلي فقط | JSON object: model:str اختياري defaultMedMO؛messages:list؛stream:bool اختياري؛حقول التوليد كما upstream،لا DTOمقيد فيgateway | 200 / Response | انظر الأخطاء المشتركة | [scr/gpu_modal/gateway/app.py:1358](../../scr/gpu_modal/gateway/app.py#L1358) |
| `POST /v1/embeddings` | `embeddings` | Gateway throttle/auth؛ داخلي فقط | JSON object: model:str اختياري defaultBGE؛input:str/list[str] كما provider/upstream | 200 / Response | انظر الأخطاء المشتركة | [scr/gpu_modal/gateway/app.py:1492](../../scr/gpu_modal/gateway/app.py#L1492) |
| `POST /v1/rerank` | `rerank` | Gateway throttle/auth؛ داخلي فقط | JSON object: model:str اختياري defaultreranker؛query:str,documents:list[str] كما provider/upstream | 200 / Response | انظر الأخطاء المشتركة | [scr/gpu_modal/gateway/app.py:1499](../../scr/gpu_modal/gateway/app.py#L1499) |
| `POST /v1/hybrid/embeddings` | `hybrid_embeddings` | Gateway throttle/auth؛ داخلي فقط | JSON object: model:str اختياري defaulthybrid؛input:list[str] كما provider/upstream | 200 / Response | انظر الأخطاء المشتركة | [scr/gpu_modal/gateway/app.py:1506](../../scr/gpu_modal/gateway/app.py#L1506) |

### فروق تمنع سوء الربط

- `POST /v1/raven/jobs/citations` يعيد `RavenLibraryCitationsResponse(citations=...)`؛ defaultstate هو `available` حتى القائمة الفارغة. `available` جاهزية metadata وليس وجود استشهاد. reply endpoints قد تعيد `none/pending` حسب المصدر والنتيجة. الرفض الثابت لـv8 بلا citations لا يتحول إلى معرفة عامة مُختلقة.
- `POST /v1/admin/lms-sync/notify` purpose `LIBRARY_ADMIN` وexact sync principal بلا channel؛ الرد202 `{accepted:true}` فقط. dedup/debounce/retry في durable worker، ولا receipt خاص بالمحاكي في production. `LmsSyncNotice` metadata فقط، لا PDF bytes أو تعليمات callback.
- `/v1/data/documents` وعمليات staging/reindex الإدارية تتأثر بـ`RAVEN_LIBRARY_MANUAL_UPLOAD_ENABLED`؛ الكود العام يحافظ على default `true` للتوافق، لكن production Compose يضبط default `false`، وlocal generator الحالي يكتب `false` صراحةً؛ عندما تكون القيمة `false` يرجع503 `manual_upload_disabled`. read/tree وsync worker ليست upload fallback. private browser PDF يتبع نفس flag في app state؛ لا تفتحه إلا بإعداد صريح ضمن نطاق الاختبار أو النشر المعتمد، فلا يُعرض الدعم كجاهز عند غلقه.
- job acceptance سريع ودائم، ليس inference متزامنًا. حالات `uncertain` لا تعاد توليدها تلقائيًا؛ same-channel HOL يمنع تجاوزها. resolve operator عملية منفصلة محروسة وليست route طالب أو workaround داخل frontend.
- library errors:403 access،404 not_found،409 conflict،400 BadRequest،503 unavailable؛ المرجع [library_error_http](../../scr/integrations/library_api.py#L858). FastAPI validation عادة422. canonical API envelope `{error,detail,request_id}`؛ browser subapp له `{detail}` مستقل، والـgateway له upstream/OpenAI-style response. لا تستبدلها بـFrappe `{message:...}`.
- gateway `/readyz` قد يعمل probes فعلية على upstream؛ ليس safe passive check أثناء عدّ طلبات النموذج. `/health` passive circuit metadata. `healthz/readyz/metrics` تشغيلية ويجب ألا تخرج عبر واجهة الطالب. `/v1/models` metadata وليس نجاح inference.

## 3. حقول schemas الفعلية

الملحق التالي AST من تعريفات DTO في المصدر، دون تشغيل التطبيق أو قراءة config. `Field(...)` يحتفظ بقيود المصدر؛ required/default كما التعريف، وحقول base class موروثة أيضًا. validators/model_validators قد تفرض علاقات إضافية؛ رابط class هو المرجع النهائي لهذه العلاقات، وليس الجدول بديلًا عنها. أسماء schema غير المستخدمة في route الحالية ليست endpoint جديدة.

### `RavenLibrarySelectionRequest` — [scr/integrations/raven_job_contract.py:25](../../scr/integrations/raven_job_contract.py#L25)

يرث: `BaseModel`.

`course_ref: StrictStr &#124; None = Field(default=None, pattern='^(?:course&#124;lms-course)/[0-9a-f]{64}$')`

`chapter_refs: list[StrictStr] = Field(default_factory=list, max_length=50)`

`lesson_refs: list[StrictStr] = Field(default_factory=list, max_length=50)`

`private_resource_ids: list[UUID] = Field(default_factory=list, max_length=50)`

`courses: list['RavenLibraryCourseSelectionRequest'] = Field(default_factory=list, max_length=8)`

### `RavenLibraryCourseSelectionRequest` — [scr/integrations/raven_job_contract.py:54](../../scr/integrations/raven_job_contract.py#L54)

يرث: `BaseModel`.

`course_ref: StrictStr = Field(pattern='^(?:course&#124;lms-course)/[0-9a-f]{64}$')`

`chapter_refs: list[StrictStr] = Field(default_factory=list, max_length=50)`

`lesson_refs: list[StrictStr] = Field(default_factory=list, max_length=50)`

`private_resource_ids: list[UUID] = Field(default_factory=list, max_length=50)`

### `RavenJobRequest` — [scr/integrations/raven_job_contract.py:67](../../scr/integrations/raven_job_contract.py#L67)

يرث: `BaseModel`.

`owner_user_id: str = Field(min_length=1, max_length=140)`

`channel_id: str = Field(min_length=1, max_length=MAX_RAVEN_IDENTIFIER_LENGTH)`

`question_message_id: str = Field(min_length=1, max_length=MAX_RAVEN_IDENTIFIER_LENGTH)`

`source_revision: StrictInt = Field(default=0, ge=0, le=2147483647)`

`question: str = Field(min_length=1, max_length=MAX_QUESTION_CHARS)`

`library_selection: RavenLibrarySelectionRequest &#124; None = None`

`image_attachment_id: StrictStr &#124; None = Field(default=None, min_length=1, max_length=255)`

### `RavenJobAccepted` — [scr/integrations/raven_job_contract.py:112](../../scr/integrations/raven_job_contract.py#L112)

يرث: `BaseModel`.

`job_id: UUID [مطلوب]`

`reply_message_id: UUID [مطلوب]`

`status: JobStatus [مطلوب]`

`source_revision: StrictInt = Field(default=0, ge=0)`

### `RavenDeliveryCallback` — [scr/integrations/raven_job_contract.py:119](../../scr/integrations/raven_job_contract.py#L119)

يرث: `BaseModel`.

`job_id: UUID [مطلوب]`

`owner_user_id: str = Field(min_length=1, max_length=140)`

`channel_id: str = Field(min_length=1, max_length=255)`

`question_message_id: str = Field(min_length=1, max_length=255)`

`source_revision: StrictInt = Field(default=0, ge=0, le=2147483647)`

`reply_message_id: UUID [مطلوب]`

`question_digest: str = Field(pattern='^[0-9a-f]{64}$')`

`reply: str = Field(min_length=1)`

### `ApiErrorResponse` — [scr/integrations/api_contracts.py:55](../../scr/integrations/api_contracts.py#L55)

يرث: `BaseModel`.

`error: str &#124; None = None`

`detail: str &#124; list[Any] [مطلوب]`

`request_id: str &#124; None = None`

### `ChatEventPayload` — [scr/integrations/api_contracts.py:63](../../scr/integrations/api_contracts.py#L63)

يرث: `BaseModel`.

`ui_session_id: UUID [مطلوب]`

`event_id: UUID [مطلوب]`

`event_type: ChatEventType [مطلوب]`

### `MemoryFactCreatePayload` — [scr/integrations/api_contracts.py:71](../../scr/integrations/api_contracts.py#L71)

يرث: `BaseModel`.

`source: Literal['native'] [مطلوب]`

`native_source_message_id: str &#124; None = Field(default=None, min_length=1, max_length=255)`

`kind: MemoryFactKind = 'preference'`

`expires_at: datetime &#124; None = None`

### `NativeMemoryFactSourceResponse` — [scr/integrations/api_contracts.py:95](../../scr/integrations/api_contracts.py#L95)

يرث: `BaseModel`.

`site: str = Field(min_length=1, max_length=255)`

`conversation_channel_id: str = Field(min_length=1, max_length=255)`

`message_id: str = Field(min_length=1, max_length=255)`

### `MemoryFactResponse` — [scr/integrations/api_contracts.py:101](../../scr/integrations/api_contracts.py#L101)

يرث: `BaseModel`.

`source: Literal['native'] [مطلوب]`

`fact_id: UUID [مطلوب]`

`source_chat_id: UUID &#124; None = None`

`source_message_id: UUID &#124; None = None`

`native_source: NativeMemoryFactSourceResponse &#124; None = None`

`kind: MemoryFactKind [مطلوب]`

`content: str [مطلوب]`

`approved_at: str [مطلوب]`

`last_used_at: str &#124; None = None`

`expires_at: str &#124; None = None`

### `MemoryFactListResponse` — [scr/integrations/api_contracts.py:120](../../scr/integrations/api_contracts.py#L120)

يرث: `BaseModel`.

`facts: list[MemoryFactResponse] [مطلوب]`

### `MemoryFactDeletedResponse` — [scr/integrations/api_contracts.py:124](../../scr/integrations/api_contracts.py#L124)

يرث: `BaseModel`.

`status: Literal['deleted'] [مطلوب]`

### `MessageFeedbackPayload` — [scr/integrations/api_contracts.py:128](../../scr/integrations/api_contracts.py#L128)

يرث: `BaseModel`.

`feedback: MessageFeedbackValue &#124; None = None`

`reason_code: str &#124; None = Field(default=None, min_length=1, max_length=MAX_FEEDBACK_REASON_CODE_LENGTH)`

`detail: str &#124; None = Field(default=None, max_length=MAX_ANALYTICS_DETAIL_BYTES)`

`suggested_answer: str &#124; None = Field(default=None, min_length=1, max_length=MAX_FEEDBACK_SUGGESTED_ANSWER_BYTES)`

### `AnalyticsReceipt` — [scr/integrations/api_contracts.py:157](../../scr/integrations/api_contracts.py#L157)

يرث: `BaseModel`.

`status: Literal['recorded', 'deduplicated', 'updated'] [مطلوب]`

### `NativeConversationReferenceResponse` — [scr/integrations/api_contracts.py:167](../../scr/integrations/api_contracts.py#L167)

يرث: `BaseModel`.

`site: str = Field(min_length=1, max_length=255)`

`conversation_channel_id: str = Field(min_length=1, max_length=255)`

### `ChatHeaderResponse` — [scr/integrations/api_contracts.py:181](../../scr/integrations/api_contracts.py#L181)

يرث: `BaseModel`.

`source: Literal['native'] [مطلوب]`

`chat_id: UUID &#124; None = None`

`native_conversation: NativeConversationReferenceResponse &#124; None = None`

`title: str &#124; None = None`

`title_source: str &#124; None = None`

`created_at: str &#124; None = None`

`last_activity_at: str &#124; None = None`

`last_activity_is_creation_fallback: bool &#124; None = None`

### `ChatMessageResponse` — [scr/integrations/api_contracts.py:202](../../scr/integrations/api_contracts.py#L202)

يرث: `BaseModel`.

`source: Literal['native'] [مطلوب]`

`message_id: UUID &#124; None = None`

`native_message: NativeMessageReferenceResponse &#124; None = None`

`role: Literal['user', 'assistant'] [مطلوب]`

`content: str [مطلوب]`

`timestamp: str [مطلوب]`

`model_used: str &#124; None = None`

`response_time_ms: int &#124; None = None`

`feedback: str &#124; None = None`

### `ChatMessagePageResponse` — [scr/integrations/api_contracts.py:220](../../scr/integrations/api_contracts.py#L220)

يرث: `BaseModel`.

`messages: list[ChatMessageResponse] [مطلوب]`

`next_cursor: str &#124; None = None`

`has_more: bool [مطلوب]`

### `ChatTitlePatch` — [scr/integrations/api_contracts.py:226](../../scr/integrations/api_contracts.py#L226)

يرث: `BaseModel`.

`title: str = Field(min_length=1, max_length=MAX_CHAT_TITLE_LENGTH)`

### `JobAcceptedResponse` — [scr/routes/schemes/common.py:14](../../scr/routes/schemes/common.py#L14)

يرث: `BaseModel`.

`job_id: str [مطلوب]`

`status: str = 'pending'`

`file_id: str &#124; None = None`

`resource_id: str &#124; None = None`

`version_id: str &#124; None = None`

### `HealthResponse` — [scr/routes/schemes/common.py:22](../../scr/routes/schemes/common.py#L22)

يرث: `BaseModel`.

`status: str [مطلوب]`

### `LibraryDeletionResponse` — [scr/routes/schemes/common.py:26](../../scr/routes/schemes/common.py#L26)

يرث: `BaseModel`.

`status: str = 'deletion_pending'`

`jobs: list[JobAcceptedResponse] = Field(default_factory=list)`

### `PrivateFileResponse` — [scr/routes/schemes/data.py:6](../../scr/routes/schemes/data.py#L6)

يرث: `BaseModel`.

`file_id: str [مطلوب]`

`filename: str [مطلوب]`

`token_count: int &#124; None = None`

`storage_mode: str [مطلوب]`

`created_at: str [مطلوب]`

`status: str [مطلوب]`

`source_size_bytes: int &#124; None = None`

`content_type: str &#124; None = None`

`origin_chat_id: str &#124; None = None`

### `PrivateFileListResponse` — [scr/routes/schemes/data.py:20](../../scr/routes/schemes/data.py#L20)

يرث: `BaseModel`.

`items: list[PrivateFileResponse] = Field(default_factory=list)`

`next_cursor: str &#124; None = None`

`total: int &#124; None = None`

### `LibraryNodeResponse` — [scr/routes/schemes/library.py:8](../../scr/routes/schemes/library.py#L8)

يرث: `BaseModel`.

`id: UUID [مطلوب]`

`local_alias: str [مطلوب]`

`kind: str [مطلوب]`

`title: str [مطلوب]`

`display_title: str &#124; None = None`

`parent_id: UUID &#124; None = None`

`course_ref: str &#124; None = None`

### `LibraryTreeResponse` — [scr/routes/schemes/library.py:18](../../scr/routes/schemes/library.py#L18)

يرث: `BaseModel`.

`items: list[LibraryNodeResponse] = Field(default_factory=list)`

### `LibraryChapterCreateRequest` — [scr/routes/schemes/library.py:22](../../scr/routes/schemes/library.py#L22)

يرث: `BaseModel`.

`course_ref: str = Field(min_length=1, max_length=255)`

`parent_alias: str = Field(min_length=1, max_length=255)`

`title: str = Field(min_length=1, max_length=512)`

### `LibraryDisplayTitleRequest` — [scr/routes/schemes/library.py:30](../../scr/routes/schemes/library.py#L30)

يرث: `BaseModel`.

`title: str = Field(min_length=1, max_length=512)`

### `LibraryResourceResponse` — [scr/routes/schemes/library.py:36](../../scr/routes/schemes/library.py#L36)

يرث: `BaseModel`.

`id: UUID [مطلوب]`

`scope: str [مطلوب]`

`course_ref: str [مطلوب]`

`chapter_ref: str &#124; None = None`

`title: str [مطلوب]`

`publication_state: str [مطلوب]`

`active_version_id: UUID &#124; None = None`

`created_at: str [مطلوب]`

### `LibraryResourceListResponse` — [scr/routes/schemes/library.py:47](../../scr/routes/schemes/library.py#L47)

يرث: `BaseModel`.

`items: list[LibraryResourceResponse] = Field(default_factory=list)`

### `LibraryVersionResponse` — [scr/routes/schemes/library.py:51](../../scr/routes/schemes/library.py#L51)

يرث: `BaseModel`.

`id: UUID [مطلوب]`

`version_number: int [مطلوب]`

`state: str [مطلوب]`

`source_name: str &#124; None = None`

`source_media_type: str &#124; None = None`

`source_kind: str [مطلوب]`

`indexed: bool [مطلوب]`

`created_at: str [مطلوب]`

### `LibraryVersionListResponse` — [scr/routes/schemes/library.py:62](../../scr/routes/schemes/library.py#L62)

يرث: `BaseModel`.

`items: list[LibraryVersionResponse] = Field(default_factory=list)`

### `LibraryVersionPreviewSourceSpanResponse` — [scr/routes/schemes/library.py:66](../../scr/routes/schemes/library.py#L66)

يرث: `BaseModel`.

`page: int &#124; None = None`

`start: int [مطلوب]`

`end: int [مطلوب]`

### `LibraryVersionPreviewChunkResponse` — [scr/routes/schemes/library.py:72](../../scr/routes/schemes/library.py#L72)

يرث: `BaseModel`.

`index: int [مطلوب]`

`text: str [مطلوب]`

`page: int &#124; None = None`

`pages: list[int] = Field(default_factory=list)`

`source_spans: list[LibraryVersionPreviewSourceSpanResponse] = Field(default_factory=list)`

`token_count: int &#124; None = None`

`boundary_reason: str &#124; None = None`

### `LibraryVersionPreviewResponse` — [scr/routes/schemes/library.py:82](../../scr/routes/schemes/library.py#L82)

يرث: `BaseModel`.

`resource_id: UUID [مطلوب]`

`version_id: UUID [مطلوب]`

`version_number: int [مطلوب]`

`state: str [مطلوب]`

`indexed: bool [مطلوب]`

`preview_text: str [مطلوب]`

`chunks: list[LibraryVersionPreviewChunkResponse] = Field(default_factory=list)`

`truncated: bool = False`

`chunking: dict[str, object] &#124; None = None`

`chunking_fingerprint: str &#124; None = None`

### `LibraryWebStageRequest` — [scr/routes/schemes/library.py:95](../../scr/routes/schemes/library.py#L95)

يرث: `BaseModel`.

`course_ref: str = Field(min_length=1, max_length=255)`

`chapter_ref: str = Field(min_length=1, max_length=255)`

`title: str = Field(min_length=1, max_length=512)`

`url: AnyHttpUrl [مطلوب]`

`idempotency_key: str = Field(min_length=16, max_length=128)`

`resource_id: UUID &#124; None = None`

### `PublicationRequest` — [scr/routes/schemes/project.py:8](../../scr/routes/schemes/project.py#L8)

يرث: `BaseModel`.

`published: bool [مطلوب]`

`version_id: UUID &#124; None = None`

### `AcademicResourceResponse` — [scr/routes/schemes/project.py:15](../../scr/routes/schemes/project.py#L15)

يرث: `BaseModel`.

`resource_id: str [مطلوب]`

`resource_type: str [مطلوب]`

`title: str [مطلوب]`

`course_offering_id: str [مطلوب]`

`published: bool [مطلوب]`

`status: str [مطلوب]`

`created_at: str [مطلوب]`

`exam_id: str &#124; None = None`

### `ProcessStatusResponse` — [scr/routes/schemes/process.py:6](../../scr/routes/schemes/process.py#L6)

يرث: `BaseModel`.

`job_id: str [مطلوب]`

`status: str [مطلوب]`

`subject_id: str [مطلوب]`

`subject_type: str [مطلوب]`

`error_code: str &#124; None = None`

### `RavenJobStatusRequest` — [scr/integrations/raven_chat_service.py:553](../../scr/integrations/raven_chat_service.py#L553)

يرث: `_RepositoryBoundedJobLocator`.

`question_message_id: str = Field(min_length=1, max_length=MAX_RAVEN_IDENTIFIER_LENGTH)`

`source_revision: StrictInt = Field(default=0, ge=0, le=2147483647)`

### `RavenReplyCitationsRequest` — [scr/integrations/raven_chat_service.py:563](../../scr/integrations/raven_chat_service.py#L563)

يرث: `_RepositoryBoundedJobLocator`.

`reply_message_id: str = Field(min_length=1, max_length=MAX_RAVEN_IDENTIFIER_LENGTH)`

### `RavenJobStatusResponse` — [scr/integrations/raven_chat_service.py:578](../../scr/integrations/raven_chat_service.py#L578)

يرث: `BaseModel`.

`job_id: str [مطلوب]`

`status: str [مطلوب]`

`updated_at: str [مطلوب]`

`terminal: 'RavenTerminalAnswerMetadata &#124; None' = None`

### `RavenTerminalAnswerMetadata` — [scr/integrations/raven_chat_service.py:588](../../scr/integrations/raven_chat_service.py#L588)

يرث: `BaseModel`.

`outcome: AnswerOutcome [مطلوب]`

`finish_reason: AnswerFinishReason &#124; None = None`

`fallback_status: AnswerFallbackStatus [مطلوب]`

`observation_kind: Literal['visual_observation'] &#124; None = Field(default=None, exclude_if=lambda value: value is None)`

### `RavenCancelledResponse` — [scr/integrations/raven_chat_service.py:622](../../scr/integrations/raven_chat_service.py#L622)

يرث: `BaseModel`.

`status: Literal['cancelled'] [مطلوب]`

### `RavenLibraryCitationResponse` — [scr/integrations/raven_chat_service.py:626](../../scr/integrations/raven_chat_service.py#L626)

يرث: `BaseModel`.

`label: str [مطلوب]`

`title: str [مطلوب]`

`page_number_zero_based: StrictInt &#124; None = Field(default=None, ge=0)`

`page_numbers_zero_based: list[StrictInt] &#124; None = Field(default=None, exclude_if=lambda value: value is None)`

`rank: StrictInt = Field(ge=1)`

`scope: Literal['public', 'private'] [مطلوب]`

### `RavenLibraryCitationsResponse` — [scr/integrations/raven_chat_service.py:639](../../scr/integrations/raven_chat_service.py#L639)

يرث: `BaseModel`.

`state: Literal['pending', 'available', 'none'] = 'available'`

`citations: list[RavenLibraryCitationResponse] [مطلوب]`

### `RavenLibraryRelevanceSourceResponse` — [scr/integrations/raven_chat_service.py:644](../../scr/integrations/raven_chat_service.py#L644)

يرث: `BaseModel`.

`label: str [مطلوب]`

`reranker_score: float &#124; None = None`

`reranker_relevance: float &#124; None = Field(default=None, ge=0, le=1)`

`reranker_relevance_transform: Literal['sigmoid-v1'] &#124; None = None`

### `RavenLibraryRelevanceResponse` — [scr/integrations/raven_chat_service.py:651](../../scr/integrations/raven_chat_service.py#L651)

يرث: `BaseModel`.

`state: Literal['pending', 'available', 'none'] [مطلوب]`

`sources: list[RavenLibraryRelevanceSourceResponse] [مطلوب]`

### `RavenReplyTerminalResponse` — [scr/integrations/raven_chat_service.py:656](../../scr/integrations/raven_chat_service.py#L656)

يرث: `BaseModel`.

`state: Literal['pending', 'available', 'none'] [مطلوب]`

`terminal: RavenTerminalAnswerMetadata &#124; None = None`

### `RavenHealthResponse` — [scr/integrations/raven_chat_service.py:661](../../scr/integrations/raven_chat_service.py#L661)

يرث: `BaseModel`.

`status: Literal['ok', 'ready'] [مطلوب]`

### `ChatLibrarySelectionRequest` — [scr/integrations/raven_chat_service.py:2463](../../scr/integrations/raven_chat_service.py#L2463)

يرث: `BaseModel`.

`lms_course: str = Field(min_length=1, max_length=MAX_LMS_COURSE_NAME_LENGTH, description='The LMS Course document name, as the bridge read it from the course page.')`

### `ChatLibrarySelectionReceipt` — [scr/integrations/raven_chat_service.py:2482](../../scr/integrations/raven_chat_service.py#L2482)

يرث: `BaseModel`.

`status: Literal['selected'] [مطلوب]`

### `ChatLibrarySelectionClearedReceipt` — [scr/integrations/raven_chat_service.py:2490](../../scr/integrations/raven_chat_service.py#L2490)

يرث: `BaseModel`.

`status: Literal['cleared'] [مطلوب]`

## 4. المنافذ المقابلة في البريدج وModal

مرجع bridge candidate منفصل: `endpoint_contracts.json` و`ENDPOINTS.ar.md` و`PRODUCTION_FASTAPI_CONTRACT.ar.md` و`BROWSER_DIRECT_HANDOFF.ar.md` و`BROWSER_LIBRARY_CONTRACT.ar.md`. هذه أسماء ملفات في حزمة البريدج المستقلة؛ لا يُنسخ كود Raven/LMS/Frappe داخل backend.

| الطرف المصدر → الوجهة | العقد والهوية | حدود البيانات |
|---|---|---|
| browser → Frappe OAuth | authorize/token/userinfo/logged_user/revoke من fixed TLS origin، PKCE single-use | لا browser-provided owner؛ opaque family محلية بعد هوية native |
| FastAPI → `raven_chat_bridge.api.native_browser_context` | POST NATIVE_READ، owner-only signed؛ schema1 owner+parent+threads | context الحالي بلا provision؛ response browser يحذف owner |
| FastAPI → `raven_chat_bridge.api.native_browser_submit_envelope` | POST NATIVE_READ owner/channel/message/revision | native saved text+selection/image IDs؛ لا متن سؤال من browser |
| FastAPI → `raven_chat_bridge.api.native_browser_pending_handoffs` | POST NATIVE_READ owner/channel/cursor | pending IDs فقط، pagination bounded |
| FastAPI → `raven_chat_bridge.api.acknowledge_browser_acceptance` | POST RESULT_WRITE exact IDs بعد DB acceptance | CAS يمنع lateack من إرجاع delivered إلى pending |
| library client → bridge signed readers | NATIVE_READ؛ native PDF/preference/attachment ports من `library_native.py` | current ACL وsource/File tuple؛ binaryPDF≤50MiB مع digest؛ لا fetchURL من الطالب |
| library-worker → `raven_chat_bridge.lms_read.lms_catalog/lms_lesson/lms_file` | NATIVE_READ sync principal؛ catalog cursor/lesson name/File metadata/range كماLmsReader | qualified service principal مع pilot/manifest/course gates بحسب reader؛ ليس enrollment طالب شرطًا عامًا للـsync principal؛ لا instructor/privatefields |
| dispatcher → bridge result callback | RESULT_WRITE owner/channel/source/revision/digest/deterministicreply | reply/citations محفوظة بعد fence؛ no duplicate insertion |
| backend → gateway → Modal | gateway credentials/signature من service فقط؛ gateway upstream proxy credential منفصل | MedMO generation؛ BGE dense embedding؛ reranker؛ hybrid embedding حسب config |

لا يوجد browser→Modal أو browser→gateway ولا SQL جامعة من المتصفح. model payloads تبنى داخل providers؛ gateway JSON passthrough ليس schema قبولًا مستقلاً لكل حقل؛ upstream هو الذي يثبت بقية شكل model response (choices أوembedding/scores)،ويُنقل status/content-type أوSSE عندstream.  gateway يتحقق modelname ويضيف default محدد،ولا يجيز model حرًا. generation503 لا يعاد تلقائيًا لأنه قد يكون بدأ inference. source [gateway app](../../scr/gpu_modal/gateway/app.py)، [providers](../../scr/stores/llm)، [Modal source](../../scr/gpu_modal). private sessions وPKCE state لا تخرج إلى traces؛ full-text LangSmith الصريح منفصل عن ambient tracing، مع حدود payload وverification receipt.

## 5. النشر وحدود القبول

هذه وثيقة source-only؛ تفعيل runtime يحتاج migrations إلى head الحالي وإعداد TLS/origin/prefix/keyring/purposes/opaque keys وقاعدة owned state وworker/gateway. API وdispatcher وlibrary-worker خدمات تشغيل منفصلة لنفس backend، لا وحدات داخل Frappe. native Frappe APIs تخدمها HTTPS الأصلية؛ لا منفذ مستقل لتثبيت app البريدج. منافذ المحاكي ليست عقود production. لا تنسخ `.env` أوkeys أوfixtures/private receipts أوpycache ضمن source upload؛لا imagebuild أو install/restart ضمن تسليم الوثيقة.

نتائج fixtures/Node/offline/MariaDB المنعزلة لا تثبت actual University OAuth/ACL/React/socket. نسخ Raven/LMS/Education/Payments المحلية العامة السابقة تختلف عن targetPress؛ قبول نسخ الهدف وإدراج الأصول داخل Raven ونقل PDF عبر handler/Response الحقيقي مع حسابي Student صحيحين تبقى أدلة منفصلة. التغطية العددية هنا inventory للمصدر،لا نسبة جاهزية ولا وعد بأن المحاكي يدعم جميع routes.

## ملحق provenance والملفات المطلوبة في release

هذه الوثيقة جديدة وضمن `docs/integration` المتجاهلة حاليًا بـGit؛ يجب إضافتها صراحةً إلى allowlist المصدر،ولا يكفي `git diff`. ملف الجرد النهائي المقترح هو نفس مسار الوثيقة مع SHA المرفق في إيصال المراجعة المحلي. لا يغيّر ذلك app freeze أو أدوات القبول. كل source reference أعلاه محلي نسبي؛ روابط مصدر البريدج في حزمته المستقلة لا تفترض وجود repository بجانب backend.

مراجع default الرفع: [strict flag parser](../../scr/shared/env_flags.py#L106)، [production Compose](../../infrastructure/production/compose.yml#L207)، [local provisioner](../../tools/fastapi_modal_local/provision_runtime.py#L37). تفعيل synthetic overlay لا يغيّر إعداد الجامعة، ولا يثبته مجرد وجود route.


## تحديث قبول التقييم المتأخر — 2026-10-16

المخطط الحالي `20261020_student_feedback_events`، أبوه `20261019_browser_sessions`. تضيف [migration](../../alembic/versions/20261020_student_feedback_events.py) جدولَي `rag_student_feedback_events` و`rag_student_feedback_gate` المملوكين فقط، وFK إلى job المملوك لا الجامعة. route `PATCH /v1/chats/{chat_id}/messages/{message_id}/feedback` نفسها تحفظ feedback وoutbox في transaction واحدة حتى حين API trace=false. `updated` تعني نجاح الحفظ المحلي، لا تسليم LangSmith. راجع [عقد التسليم](STUDENT_FEEDBACK_LANGSMITH_DELIVERY_20261016.ar.md)، [worker](../../scr/integrations/student_feedback_delivery.py)، [repository](../../scr/DB/crud/student_feedback_events.py)، [owned owner lookup](../../scr/DB/crud/answer_read_model.py).

`root.extra.metadata` snapshot عند answer export؛ لا يعاد تصدير الجواب أو تحديث ذلك snapshot لتقييم لاحق. الحالة الحالية للتقييم هي أعلى immutable revision من `raven_student_feedback_event`؛ revisions السابقة audit history، وclear tombstone بلا numeric score. لا ينقل العامل reason/detail/suggested_answer أو نص الطالب.

Root أثبت فعليًا في البيئة synthetic `raven.localhost` عند 03:25:03 ثلاث revisions like→dislike→cleared على job `e54bd3ea-871f-5f8a-827b-ef5ca62417e1` ونفس root `01a14270-15b3-7d83-9d35-25e449e251a6`: ست PATCH مع duplicates دون أحداث إضافية، وثلاثة SDK events أنشأها dispatcher. observer SDK writes=0؛ hashes لمدخلات ومخرجات root بقيت نفسها، وmodel/GPU calls=0. إيصال Root: `ROOT_STUDENT_FEEDBACK_E54_ACTUAL_R1_RESULT.json`؛ هذا قبول route/DB/worker/SDK في البيئة المملوكة، وليس native Raven UI أو جامعة.

صححت [بوابة postflight](../../tools/verify_chat_schema_postflight.py) شرط ERP `tabUser` القديم؛ تتفقد المخطط المملوك وhead/columns/indexes/triggers/retired checks فقط. Root أثبت مرورها عند 03:21:08. تبقى private upload، اختبارات timer/new IDs، native browser وproduction acceptance غير مكتملة؛ هذه الوثيقة لا تعلن release جاهزًا.
