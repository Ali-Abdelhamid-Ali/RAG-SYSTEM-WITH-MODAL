السلام عليكم ورحمة الله،

هذا هو **الإشعار الرسمي**: خدمة المساعد جاهزة لاختبار التطبيق بكل ميزاتها على الموقع الأساسي. وأي إشعار سابق لا يُعتمد.

## 1. مرجع الإصدار المنشور
- **الـcommit:** `1cb02628aaea11b1b7c2b532a9793fc096177ede` (`1cb0262`).
- **تاريخ الرفع:** 2026-11-04، الساعة 21:06 UTC.
- **العنوان:** `https://motc.albasarcamp.org/assistant-api`، والمسارات تحت `/v1/assistant/`.

## 2. العقد المحدَّث
مرفق `MOBILE-DEVELOPER-REPLY.ar.md`، وهو مرجع التنفيذ. ويتضمن:
- **العناوين التسعة،** ومنها:
  - `GET /v1/assistant/courses`؛
  - `GET /v1/assistant/courses/{course}/lessons`.
- **القسم 2.10:** شكل استجابة قائمة الفصول والدروس، **وجدول حالات الخطأ كاملًا:**
  - `401` `AuthenticationError`؛
  - `404` `DoesNotExistError`؛
  - `417` `ValidationError`؛
  - `429` و`503` مع `Retry-After`.
- **القسم 2.3:** نوعا المصدر `published_course_lesson` و`student_file` ومعه `file_id`. و`citations[].lesson` هو `Course Lesson.name` نفسه.

**مثال حقيقي من الإنتاج (المقرر `assistant-canary`):**
```json
{"course": "assistant-canary", "chapters": [
  {"chapter": "1815 Assistant Canary Chapter", "title": "Assistant Canary Chapter", "chapter_number": 1,
   "lessons": [{"lesson": "1816 Assistant Canary Lesson", "title": "Assistant Canary Lesson",
                "lesson_number": 1, "has_material": true}]}]}
```
**تحققنا أن الترقيم مطابق لما يعيده `eye_college.get_course_detail`، وأن `get_lesson` يعيد اسم الدرس نفسه.** فالمطابقة بالاسم التي ستجرونها قبل فتح الدرس تنجح.

## 3. ما اختبرناه على الإنتاج (32 من 32 ناجحة)
اختبرنا بالطالب التجريبي، وبالطريقة نفسها التي يدخل بها التطبيق (OAuth، الكود مع PKCE، والعميل `eye_college_mobile`)، ومن المسار العام:
- **الإتاحة والمصادقة:** `401`، و`status`، و`404`.
- **القوائم:** المقررات، والفصول والدروس.
- **كل حالات الرفض:** `403` و`417`.
- **السؤال:**
  - على المقرر كله، بمصادر مرقّمة تحمل اسم الدرس ورقمي الفصل والدرس؛
  - على درس محدد؛
  - بلا مادة؛
  - وإعادة الطلب بالـ`request_id` نفسه.
- **ملفات الطالب:** الرفع، ثم `ready`، ثم سؤال يستشهد بالملف كـ`student_file` ومعه `file_id`، ثم الحذف، ثم `404` لملف غيره.
- **السجل بالصفحات.**
- **الصور:** PNG، وأربع صور، وDICOM.

## 4. حساب الاختبار
- `student-a@test.albasarcamp.org`، في المقرر `assistant-canary`.
- كلمة المرور تصلكم من إدارة الكلية عبر القناة الآمنة المتفق عليها.

نرجو إبلاغنا بموعد نسخة الاختبار ورقمها ونوع البناء عندما تتحدد. وعند أي مشكلة أرسلوا: المسار، وكود الحالة، و`exc_type`، و`request_id`، ووقت الطلب.

شكرًا لكم.
فريق المساعد الدراسي
