# ملف تسليم: تجربة الربط الجديد على الـstaging

**الموقع:** `motc-staging.albasarcamp.org`
**مين ينفّذ:** المالك بنفسه. سياسة BDC بتمنع Claude إنه يتحكم في المتصفح.
**الهدف:** نتأكد إن الـAPIs اللي بنعتمد عليها شغالة زي ما الكود متوقع. **مفيش أي تعديل في Raven أو في كود الجامعة.** كل اللي هيتعمل إعدادات من لوحة التحكم بس.

## ١. الإعدادات (مرة واحدة، بحساب Administrator)

1. **حساب «مساعد الكلية»:**
   - افتح `/app/user/new`. الإيميل مثلًا `assistant@motc-staging...`، والاسم «مساعد الكلية».
   - ضيف الـrole اسمه `Raven User`.
   - من صفحة اليوزر: **Settings ← API Access ← Generate Keys**. احفظ الـkey والـsecret في ملف على جهازك فيه سطر واحد `key:secret`، وصلاحية الملف `chmod 600`.
   - **ماتبعتش الـkey في الشات.**
2. **يوزر الخدمة (قراءة بس):**
   - اعمل يوزر تاني ومعاه API key بنفس الطريقة.
   - من **Role Permission Manager** اعمل role جديد read-only، صلاحيته **قراءة بس** على:
     - `LMS Enrollment`
     - `LMS Course`
     - `Course Chapter`
     - `Course Lesson`
     - `Student`
     - `User`
   - ضيف الـrole ده لليوزر.

## ٢. التجربة اليدوية (5 دقايق)

1. ادخل بحساب طالب تجريبي ← افتح `/raven` ← ابدأ محادثة خاصة (DM) مع «مساعد الكلية».
   - **هل لقيته في البحث؟** (أيوه / لأ)
2. اكتب رسالة. ومن صفحة رسالة المساعد، أو بالـAPI، اتأكد إن الحاجات دي بتشتغل بحساب المساعد. الأوامر دي بتتنفذ من الترمينال بتاعك، بالـkey بتاع المساعد:
   ```bash
   curl -s -H "Authorization: token KEY:SECRET" "https://motc-staging.albasarcamp.org/api/resource/Raven%20Message?fields=%5B%22name%22,%22owner%22,%22channel_id%22,%22modified%22%5D&limit_page_length=5"
   ```
   - **هل بيرجّع رسايل محادثات المساعد بس؟**
3. **رد من المساعد:**
   ```bash
   curl -s -X POST -H "Authorization: token KEY:SECRET" -H "Content-Type: application/json" \
     -d '{"channel_id":"<DM_ID>","text":"<p>⏳ بجهّز الإجابة…</p>"}' \
     "https://motc-staging.albasarcamp.org/api/method/raven.api.raven_message.send_message"
   ```
4. **تعديل الرد:** خد `name` من الرد اللي فات.
   ```bash
   curl -s -X PUT -H "Authorization: token KEY:SECRET" -H "Content-Type: application/json" \
     -d '{"text":"<p>الإجابة النهائية</p><p><strong>المصادر:</strong> تجربة</p>"}' \
     "https://motc-staging.albasarcamp.org/api/resource/Raven%20Message/<NAME>"
   ```
   - **هل التعديل ظهر عند الطالب لحظيًا، من غير reload؟** وهل علامة «edited» شكلها مقبول؟
5. **صورة:** الطالب يبعت صورة في الـDM. وبعدين نزّلها بحساب المساعد:
   `curl -s -o /tmp/x -H "Authorization: token KEY:SECRET" "https://motc-staging.albasarcamp.org/private/files/<file>"`
6. **المقررات بيوزر الخدمة:**
   `curl -s -H "Authorization: token SVC_KEY:SVC_SECRET" "https://motc-staging.albasarcamp.org/api/resource/LMS%20Enrollment?filters=%5B%5B%22member%22,%22=%22,%22<student-email>%22%5D%5D&fields=%5B%22course%22%5D"`

7. **token الموبايل:**
   - لازم طالب يكون مسجّل دخول في تطبيق الموبايل على الـstaging. لو التطبيق مش متاح، يبقى أي OAuth Bearer token متطلّع لنفس الـclient `eye_college_mobile`.
   - بالـtoken ده، شغّل الأمر ده من الترمينال بتاعك:
     ```bash
     curl -s -H "Authorization: Bearer <TOKEN>" "https://motc-staging.albasarcamp.org/api/method/frappe.auth.get_logged_user"
     ```
   - **المتوقع:** يرجّع `{"message": "<إيميل الطالب>"}`.
   - **وكمان:** نفس الأمر بـtoken غلط لازم يرجّع 401.
   - **ماتبعتليش الـtoken.**

## ٣. ابعتلي النتايج (أيوه / لأ لكل نقطة، من غير أي keys)

| # | النقطة | النتيجة |
|---|---|---|
| 1 | الطالب لقى «مساعد الكلية» وفتح معاه DM | |
| 2 | الـpoll بيرجّع محادثات المساعد بس | |
| 3 | `send_message` اشتغل | |
| 4 | الـ`PUT` اشتغل، وظهر لحظيًا، وشكل «edited» مقبول | |
| 5 | الصورة اتنزلت بحساب المساعد | |
| 6 | يوزر الخدمة قرا `LMS Enrollment` | |
| 7 | الـHTML ظهر صح (عريض، وفقرات، وقوايم) | |
| 8 | `get_logged_user` بالـBearer رجّع إيميل الطالب، والـtoken الغلط رجّع 401 | |

بعد ما تبعتهم، هنظبط الإعدادات، ونشغّل `raven-inbox` على الـstaging بالـkeys، **بعد موافقتك**.
