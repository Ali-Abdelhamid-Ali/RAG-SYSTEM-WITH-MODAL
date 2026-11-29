# كتالوج `tools/`: الفهرس

`tools/` فيه 270 ملف متتبَّع (`git ls-files tools`). الكتالوج مقسوم على 3 ملفات، والتلاتة مع بعض بيغطّوا الـ270 ملف كلهم، من غير تكرار ولا نقص:

| الملف | المجلدات | عدد الملفات |
|---|---|---:|
| [CATALOG-tools-load.md](CATALOG-tools-load.md) | `tools/load` (k6، والـfakes، وبنك الأسئلة، والـsampler والـanalyzer، والـrig) | 92 |
| [CATALOG-tools-dev.md](CATALOG-tools-dev.md) | `tools/dev`، و`tools/dev_console`، و`tools/answer_evaluation`، و`tools/langsmith_verification` | 65 |
| [CATALOG-tools-ops.md](CATALOG-tools-ops.md) | `tools/production`، و`tools/ops`، و`tools/cluster`، و`tools/lms_content`، و`tools/lms_sync`، و`tools/chat_jobs`، و`tools/fastapi_modal_*`، و`tools/loadtests`، و`tools/student_simulation`، وملفات جذر `tools/` | 113 |

كل مدخل في الملفات دي فيه: الغرض، وأمر التشغيل الفعلي، والمدخلات والمخرجات، وأسماء متغيرات البيئة، ومين بيستدعيه، والواجهة العامة بـ`path:line` متحقق منها.
