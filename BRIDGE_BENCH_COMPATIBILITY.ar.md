# نطاق compatibility pins للـbench

تثبت حزمة bridge في ملفات metadata الثلاثة openai==3.35.1 وstarlette==1.9.0 لحماية final environment للـbench المراجع، دون imports أو وظائف جديدة. هذه pins لا تصلح تعارضات native الموروثة: Frappe/PyJWT وLiteLLM/OpenAI مقابل openai-agents، ولا تحول pip check إلى PASS. ليست full dependency freeze ولا تمنع اختلاف intermediate build layers. لا تغيير native apps أو Press.

صورة FastAPI الإنتاجية تثبت requirements-api/chat وscr/shared، ولا تثبت root أوnested bridge package، لذلك لا تدخل هذه pins عبر المسار الحالي.

القبول يحتاج build جديدًا ومراجعة صورة فعلية: كل native baseline versions محفوظة مع الإضافات الثلاث المسموحة فقط، source/profile/SDK guards محفوظة، ولا قبول تلقائي لـduplicates. لا bench أوinstall بناءً على اختبارات metadata وحدها.

الاستيراد الأصلي run-15 محفوظ تاريخيًا؛ اقتراحنا يغيّر metadata فقط في ملفي bridge من أصل120 entry. original manifest SHA256: `f770ba121b0a5262f03baaa1703934cdba51718c290060b8c82392d7141c46ae`. الحقل canonical_delta يصف هذا الاشتقاق من06b؛ لا ادعاء أن bytes metadata بقيت مطابقة للأرشيف الأصلي.
