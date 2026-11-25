# نتائج k6 على منصة الحمل المحلية (2026-11-25)

- **الهدف:** `https://127.0.0.1:18443` (compose project `rag-loadtest`): الـapi وثلاثة dispatchers والـgateway وMariaDB وRedis وQdrant حقيقية، وFrappe وModal وهميان (`motc.load.test` و`fake-modal.load.test`). **مفيش أي نداء للجامعة ولا لـModal الحقيقي.**
- **الطلاب:** 600 رمز اختباري (`lt-N` ← `sN@load-test.invalid`)، والمقرر `geometrical-optics`.
- **الصورة:** إصدار المنصة الحالي، لا كود هذا الفرع. القياس يثبت عقد الـAPI وأدوات k6، وأرقام الـGPU الوهمي ليست سعة إنتاج.
- **الأمر:** `BASE_URL=https://127.0.0.1:18443 K6_INSECURE_SKIP_TLS_VERIFY=true TOKENS_FILE=… COURSE=geometrical-optics bash run.sh <scenario>`

| السيناريو | الإعداد | الطلبات | أُجيب | فشل HTTP | ask→answer p50 / p95 / max | الحدود |
|---|---|---|---|---|---|---|
| smoke | 1 تكرار | 1 | 1/1 | 0 | 6.7 ث | نجحت |
| contract | كل الـ9 endpoints، مع رفع وحذف ملف (`CONTRACT_FILES_WRITE=1`) | 1 تكرار | 25/25 check | 0 | 5.7 ث | نجحت |
| load | 2/ث لمدة 1 د | 119 | 119/119 | 0 | 5.9 / 7.5 ث | نجحت |
| stress | 3 ← 6 ← 12/ث، 1 د لكل مرحلة | 810 | 810/810 | 0 | 5.8 / 7.3 / 7.7 ث | نجحت |

- `dropped_iterations` = 0 في كل السيناريوهات، و`checks` 100%.
- **ملاحظة تشغيل:** شهادات المنصة الوهمية انتهت 2026-11-24 وجُدّدت (CA جديد صالح لسنة)، وأُعيد بناء `ca-bundle.pem` في volume الأسرار المحلي.
- burst (3500) وsoak لم يُشغَّلا على اللابتوب؛ مكانهما السيرفر أو الكلاستر بقرار المالك.
