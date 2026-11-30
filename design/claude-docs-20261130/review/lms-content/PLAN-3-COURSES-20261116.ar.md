# خطة رفع مواد المالك لـ3 مقررات (2026-11-16) — مسودة، مستنية موافقة

**المصدر:** `/Users/bdc/Desktop/ali's file/educational files` (39 ملف، 278 MB).
**قرار المالك (2026-11-16):** نوزّع الملفات حسب محتواها مش حسب اسم الفولدر. ومفيش أي مقرر تاني بيتلمس.
**لحد دلوقتي:** قراية بس. مارفعناش ولا مسحنا أي حاجة.

## المقررات
| المقرر في الـLMS | الكود | اللي فيه دلوقتي |
|---|---|---|
| `geometrical-optics` | OPTO1101 | توصيف المقرر بس في الـLMS، و**12 مقال Wikipedia** بتوعنا في مكتبتنا (`content-import`، 2026-11-08) |
| `human-anatomy-and-physiology` | BS1101 | توصيف المقرر بس. مفيش حاجة لينا في المكتبة |
| `microbiology` | BS1203 | توصيف المقرر بس. مفيش حاجة لينا في المكتبة |

## توزيع الملفات على الدروس (حسب المحتوى)
### Geometrical Optics (OPTO1101): محاضرات د. عاطف بابكر من فولدر «Human Anatomy and Physiology»
| الملف | الموضوع | الدرس |
|---|---|---|
| Optics (1).ppt | طبيعة الضوء | 0374 Introduction |
| Optics (2).ppt | خواص الضوء، والانعكاس | 0374 Introduction |
| Optics (3).ppt | المرايا الكروية | 0377 Mirror system |
| Optics (4).ppt | قوانين الانكسار | 0375 Snell slaw, applications |
| Optics (5).ppt | العمق الحقيقي والظاهري | 0375 Snell slaw, applications |
| Optics (6).ppt | المنشور | 0379 Prisms |
| Optics (7) (1).ppt | المنشور (زي 6)، وبعده تكوين الصورة بالعدسات | 0378 Lens system |
| Optics (8).ppt | تصنيف العدسات | 0378 Lens system |
| Optics (9).pptx | التكبير | 0376 Para approximation, sign convention |

### Human Anatomy and Physiology (BS1101): ملفات العين
| الملف | الدرس |
|---|---|
| introduction..pdf، وcornea_sclera-2.pdf، وretina.pdf، وeyelid-7.pdf، وlacrimal system-8.pdf، وformation_of_image.pdf، وvisiual_pathway-5.pdf، و6. ocular movement.pdf (د. النجيد) | 0343 Visual pathway and relations |
| Ocular Anatomy 2.pdf، وOcular Anatomy 3.pdf، وOcular Anatomy 4 end.pdf (يوسف عثمان، من فولدر «Geometrical optics») | 0343 Visual pathway and relations |
| Ocular Anatomy 4 end.pptx | مش هيترفع، لأنه نفس الـPDF |
| Module 1 Introduction to Medical Terminology.pdf | **محتاج قرار** (مالوش درس مناسب) |

### Microbiology (BS1203): 14 محاضرة لـد. الخير عبد المحمود
| الملف | الدرس |
|---|---|
| (1) Importance، و(2) Classification of microorganisms | 0451 |
| (3) Bacterial Classification | 0452 |
| (4) و(14) Fungi | 0453 |
| (6) Blood cells | 0454 |
| (5) Viral diseases | 0455 |
| (9) Sexually transmitted diseases | 0456 |
| (10) DNA Viruses | 0457 |
| (7) Blood hemostasis and examination | 0458 |
| (13) Eye infections | 0459 |
| (11) Basic principles of immunology، و(12) Ocular disorders (محتواها مناعة) | 0460 |
| (8) Sterilization and disinfection | 0461 |

## قرار المالك (2026-11-16): الرفع على الـLMS نفسه (الاختيار ب)
- **الأداة:** `tools/lms_content --target lms`. بترفع كل ملف كمرفق للدرس (`upload_file` على حقل `content`)، **ومابتعدّلش نص الدرس**.
- **ناقص:**
  - **حساب كتابة من الجامعة:** ملف `key:secret` صلاحياته 0600. اللي عندنا دلوقتي مفتاحين بس: البوت (Raven User)، وحساب الخدمة (قراية بس). والاتنين مش هيتستعملوا للكتابة.
  - **backup لموقع الجامعة:** عن طريق إبراهيم/Press.
  - **إيقاف المزامنة اليومية عندنا:** `RAG_LMS_SYNC_ENABLED=false` لحد ما الرفع يخلص.
  - **الموافقة على تنزيل LibreOffice.**
- **ملحوظة:** المرفق مش بيظهر للطالب في صفحة الدرس غير لو نص الدرس فيه لينك ليه. ده تعديل في الدرس، وقرار 11-08 مابيسمحش بيه.

## اللي مستني قرار المالك
1. **22 ملف `.ppt` قديم:** سستمنا بيقرا PDF وPPTX وDOCX وTXT بس. الحل نحوّلهم لـPDF بـLibreOffice، ودي محتاجة تنزيل LibreOffice على الماك (`brew install --cask libreoffice`، حوالي 700 MB).
2. **مكان الرفع:**
   - **(أ) مكتبتنا** (`tools/lms_content --target library`، زي 11-08): مربوط بالدرس، ومن غير حساب كتابة في الـLMS، والـLMS نفسه مابيتغيّرش. الطلاب بيتجاوبوا منه، بس مش هيشوفوه في صفحة الدرس.
   - **(ب) الـLMS نفسه:** محتاج حساب كتابة من الجامعة، وbackup للموقع، وإيقاف المزامنة لحد ما الرفع يخلص.
3. **الـ12 مقال Wikipedia** في Geometrical Optics: نمسحهم (من مكتبتنا بس) لما المحاضرات الحقيقية ترتفع؟
4. **Medical Terminology** و**الفيديوهين** (`.mkv` و`.mp4`، حوالي 90 MB لكل واحد، والسستم مابيقراش فيديو): نتخطاهم؟
