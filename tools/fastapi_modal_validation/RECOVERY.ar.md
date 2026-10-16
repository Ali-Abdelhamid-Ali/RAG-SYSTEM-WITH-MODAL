# مراقبة job المقبول دون إرسال سؤال جديد

الخطأ المثبت في الأداة السابقة: status وcitations كانا موقّعين بـchat-metadata، بينما middleware الأصلي PRE_PARSE_JOBS_PATHS يفرض jobs. صُححت الأدوات فقط؛ لا تغيير API/auth التطبيق. اختبار HTTP يمر actual SignedServiceAuthMiddleware مع SDK الحقيقي وDTOs الأصلية؛ old purpose401، jobs يصل للhandler. SQL/Qdrant/replay persistence في هذا الاختبار doubles معلنة، بلا network/Modal.

المحاولة الحية الأصلية محفوظة كما هي: job `5393a027-e070-5d8d-96a8-dc0cc504f7a0` وreply المتوقع `c0d74891-9bfa-57ec-b22b-412abfe682aa`. ملف الحجز `job-warm-r1.json` بصمة `56ef5b0855508e30ce34e6275690c4b112c54e9f38da47bac26e1e034ed1381a`، وفيه before.answer_jobs=[]؛ يظل مرجعًا ولا يُكتب فوقه. dispatcher boot failure مستقل، فلا يعاد live-job ولا تُنشأ question identity جديدة.

بعد أن يتحقق root من إعادة dispatcher المملوك، يُشغَّل الأمر داخل validation runtime المملوك، بنفس البيئة والـfixture الأصلية. يملأ root مسار marker وفق mount الفعلي الذي استخدمه؛ لا ينسخه كمجلد fixture جديد ولا يعدل run_id أو question_message_id.

```sh
python -m tools.fastapi_modal_validation.recover_job \
  --fixture /run/validation/fixture/fixture.json \
  --original-reservation ORIGINAL_CONTAINER_PATH/job-warm-r1.json \
  --original-sha256 56ef5b0855508e30ce34e6275690c4b112c54e9f38da47bac26e1e034ed1381a \
  --receipt /var/lib/validation/job-warm-r1-recovery-observe.json \
  --owner-approved-live
```

هذا الأمر **0 initial question posts و0 repeat posts**. يثبت SHA الحجز وrun_id وbefore فارغة ثم current SQL row واحدة بنفس deterministic job ID قبل HTTP. native job.reply_message_id يجب أن يكون null لأنه ليس projection Message؛ raven_reply_message_id يكون null قبل delivery أو UUID المتوقع بعده. expected reply intent يُشتق من الدالة الأصلية، ثم يشترط exact API reply UUID عند repeat. يستعمل status/citations للـjob الموجود، ينتظر delivered model/page citation وnative summary followup delivered، ويقرأ scoped snapshots/callback. إذا بقيpending أوحدث outage، لا يعيد initial POST. STARTING observation والنتيجة منفصلان ولا retry تلقائي. max polling300×2s كما قبل؛ لا تغيير مهلات النماذج.

لإثبات التكرار، يجوز root استعمال **نفس الحجز الأصلي ونفس fixture** مع receipt جديد وإضافة `--repeat-existing` صراحة. لا يُرسل POST /jobs إلا بعد delivered+followups، وبنفس payload/owner/source ID/revision/selection، ويشترط نفسjob/reply. الطلب واحد فقط. يتطلب `VALIDATION_EXCLUSIVE_GATEWAY=true` وثبات process_start/counters؛ document/index snapshots وattempts وgateway deltas يجب أن تبقى0. دون flag تكون حقول repeat proof=null ولا يزعم الاختبار نجاح تكرار لم ينفذه.

`gateway_before` للمحاولة الأصلية لم يُحفظ قبل فشل harness؛ النتيجة تسجل `NOT_RECORDED_BY_ORIGINAL_ATTEMPT` ولا تعيد بناء initial delta أوتخترعه. يمكن فقط قياس repeat baseline الجديدة بعد انتهاءfollowups. لا يثبت rawcounter عددinferناجحًا أو billing، ولا تعني fixtures قبول الجامعة الحقيقي.
