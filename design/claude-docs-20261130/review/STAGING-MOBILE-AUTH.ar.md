# فحص auth الموبايل على staging (خطوات للمالك، 2026-11-02)

الهدف: نتأكد بـtoken حقيقي من staging إن شكل رد `introspect_token` و`get_logged_user`
هو اللي الكود بتاعنا متوقعه، وإن `/v1/assistant/ask` المحلي بيقبل الـtoken ده.
**إنت اللي بتعمل الخطوات دي بنفسك.** الوكلاء ممنوعين يتحكموا في المتصفح، وممنوعين كمان يكلموا سيرفرات الجامعة.

## اللي السكريبت بيطبعه واللي مابيطبعهوش
- **بيطبع:** أسماء الحقول وأنواعها، وقيمة `active`، وقيمة `client_id`، وكام دقيقة فاضلة على `exp`،
  وهل رجع email أو user (نعم/لا بس).
- **مابيطبعش أبدًا:** الـtoken، ولا الإيميل، ولا اسم المستخدم.

## الخطوات
1. **هات token حقيقي من staging.** سجّل دخول بحساب طالب تجريبي من تطبيق الموبايل
   (client `eye_college_mobile`، PKCE). خد الـaccess token من أدوات التطبيق بتاعتك.
   ماتلزقهوش في أي شات أو ملف.
2. **حط الـtoken في متغير بيئة في الترمنال بتاعك:**
   ```bash
   read -rs STAGING_MOBILE_TOKEN && export STAGING_MOBILE_TOKEN
   ```
   ولو سبته فاضي، السكريبت هيطلبه منك وهو مخفي.
3. **افحص Frappe لوحده:**
   ```bash
   .venv/bin/python tools/dev/staging_mobile_auth_check.py --site https://<staging-site>
   ```
   **المتوقع:**
   - `active = True`؛
   - `client_id = 'eye_college_mobile'`؛
   - `exp in minutes` رقم موجب، أقل من أو يساوي 60 تقريبًا؛
   - `get_logged_user: HTTP 200` و`user returned = True`.
4. **افحص الـAPI المحلي بالـtoken ده (اختياري):**
   - لازم الـAPI المحلي يكون شغال بـ`RAVEN_INTEGRATION_MODE=rest` و`ASSISTANT_MOBILE_API_ENABLED=true`.
   - ولازم `LIBRARY_IDENTITY_SOURCE` **يكون مش** `dev_static`، و`FRAPPE_REST_BASE_URL` يشاور على staging
     (ومعاه ملفات مفاتيح الـservice وحساب المساعد على staging).
   - ⚠️ لو المسار `dev_static`، الـtoken الحقيقي هيترفض بـ401، وده **متوقع**.
   ```bash
   .venv/bin/python tools/dev/staging_mobile_auth_check.py --site https://<staging-site> \
     --api http://127.0.0.1:18080 --course <اسم كورس LMS الطالب مسجّل فيه> --question "What is the cornea?"
   ```
   **المتوقع:** `HTTP 200` ومعاه `status`، أو `403 PermissionError` لو الطالب مش مسجّل في الكورس.
   - 401 معناها إن الـtoken اترفض. راجع الخطوة 3.
   - 429 معناها إن المحاولات الفاشلة من نفس الـIP كترت. استنى دقيقة.
5. **امسح المتغير:** `unset STAGING_MOBILE_TOKEN`.

## لو النتيجة مختلفة
ابعت الأسطر المطبوعة زي ما هي، لأنها مافيهاش أي سر. خصوصًا:
- لو `exp` جه نوعه `float` أو `str`؛
- لو الحقول جت جوه `message`؛
- لو `client_id` مختلف. وقتها ضيفه في `ASSISTANT_MOBILE_ALLOWED_CLIENT_IDS`.
