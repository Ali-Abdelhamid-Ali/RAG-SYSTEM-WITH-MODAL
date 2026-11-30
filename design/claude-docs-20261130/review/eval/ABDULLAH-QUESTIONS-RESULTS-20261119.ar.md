# نتايج أسئلة مواد عبد الله: قبل وبعد (2026-11-19)

- **قبل:** كود الإنتاج `d4b713f` (الصبح، `v0-abdullah`).
- **بعد:** الكود المحلي الجديد على نفس الموديل (`q19-base-abd`): التريس الصح، والصفحة الدقيقة، ومكان الـFACT. **التقطيع الجديد لسه مااتطبقش** (محتاج إعادة رفع)، فالمقاطع نفسها هي هي.
- **وكمان:** نسخة «سطر برّه المادة» من الموديل (`q19-nomatch-abd`) للأسئلة 12–14.
- كل الإجابات من MedMO-8B-Next، بطريقة greedy، فالفروق بين التشغيلتين صغيرة.

## الجدول المختصر

| # | المقرر | السؤال | عدد المقاطع (قبل ← بعد) | المرجع قبل | المرجع بعد | الحكم |
|---|---|---|---|---|---|---|
| abd01 | Geometrical Optics | What is the angle of deviation of a thin prism and how does it depend on the refractive index? | 8 ← 8 | • {{1}}Optics (6) — شرائح 6–8 | • {{1}}Optics (6) — شريحة 7 | ✅ صحيحة (d = a(n−1)) ومن الشريحة الصح |
| abd02 | Geometrical Optics | ايه هو قانون سنل للانكسار وازاي بنستخدمه؟ | 3 ← 3 | • {{1}}Optics (4) — شرائح 4–11 | • {{1}}Optics (4) — شرائح 4–11 | ✅ صحيحة بس مختصرة؛ مدى الشرائح فضل كامل لأن الإجابة عربي |
| abd03 | Geometrical Optics | What is the power of a lens and what is its unit? | 8 ← 8 | • {{1}}Optics (7) (1) — شرائح 11–24 | • {{1}}Optics (7) (1) — شريحة 16 | ✅ صحيحة ونص الشريحة 16 بالحرف |
| abd04 | Human Anatomy and Physiology | What are the layers of the retina? | 8 ← 8 | • {{1}}retina — ص 7–12 | • {{1}}retina — ص 12 | ❌ غلط: «pigmented/nervous/photoreceptor». القايمة الصح (photoreceptor/bipolar/ganglion) مقطوعة بين مقطعين؛ هتتصلح بعد إعادة الرفع |
| abd05 | Human Anatomy and Physiology | ايه وظيفة القرنية وطبقاتها؟ | 2 ← 2 | • {{1}}cornea_sclera-2 — ص 1–9 | • {{1}}cornea_sclera-2 — ص 1–9 | ✅ صحيحة من شرح القرنية |
| abd06 | Human Anatomy and Physiology | How is aqueous humour produced and drained? | 3 ← 3 | • {{1}}cornea_sclera-2 — ص 10–12 | • {{1}}cornea_sclera-2 — ص 12 | ✅ صحيحة |
| abd07 | Microbiology | What is the difference between sterilization and disinfection? | 2 ← 2 | • {{1}}(8) Sterilization and disinfection — شرائح 1–10 | • {{1}}(8) Sterilization and disinfection — شريحة 2 | ✅ صحيحة (التعريفين من الشريحة 2) |
| abd08 | Microbiology | ايه الفرق بين التعقيم والتطهير؟ | 2 ← 2 | • {{1}}(8) Sterilization and disinfection — شرائح 1–10 | • {{1}}(8) Sterilization and disinfection — شرائح 1–10 | ✅ صحيحة. في تشغيلة الصبح كانت مكررة بقالب «يُعرَّف…بأنه»، وفي دي لأ (الـgreedy مش ثابت 100% بين التشغيلات) |
| abd09 | Microbiology | What are the conditions used in an autoclave? | 1 ← 1 | • {{1}}(8) Sterilization and disinfection — شرائح 19–31 | • {{1}}(8) Sterilization and disinfection — شريحة 30 | ❌ مضللة: شروط Ethylene Oxide اتقدّمت كـautoclave عادي. الملف مافيهوش تعقيم بالبخار؛ الصفحة الدقيقة (شريحة 30) بتكشف ده للطالب |
| abd10 | Microbiology | What is the difference between the cell wall of Gram positive and Gram negative bacteria? | 1 ← 1 | • {{1}}(3) Bacterial Classification — شرائح 1–17 | • {{1}}(3) Bacterial Classification — شريحة 2 | ✅ صحيحة (peptidoglycan)، بس جزء منها من معرفة الموديل |
| abd11 | Microbiology | What are the common bacterial causes of conjunctivitis? | 1 ← 2 | • {{1}}(13) Eye infections — شرائح 1–11 | • {{1}}(13) Eye infections — شريحة 8 | ⚠️ القايمة من شريحة blepharitis (8)، ومعاها إضافات من الموديل |
| abd12 | Geometrical Optics | What is the difference between sterilization and disinfection? | 0 ← 0 | — | — | برّه المقرر: إجابة عامة صح |
| abd13 | Geometrical Optics | ايه الفرق بين التعقيم والتطهير؟ | 0 ← 0 | — | — | ⚠️ برّه المقرر: إجابة ضعيفة، بتعرّف الاتنين تقريبًا بنفس التعريف ومابتفرّقش بينهم بوضوح |
| abd14 | Human Anatomy and Physiology | What is Snell's law? | 0 ← 0 | — | — | برّه المقرر: إجابة عامة صح |

## التفاصيل لكل سؤال

### abd01: What is the angle of deviation of a thin prism and how does it depend on the refractive index?
- **المقرر:** Geometrical Optics · **البحث الإنجليزي:** `angle of deviation thin prism refractive index` · **النوع:** study_question · **الزمن:** 8.13 ث
- **أعلى صلة:** قبل 0.6972 ← بعد 0.7326
- **المقاطع اللي وصلت للموديل (بعد):**
  - Optics (6) (chunk 3، صفحات/شرائح 7–8): صلة 0.733 [extra_1]
  - Optics (6) (chunk 1، صفحات/شرائح 3–5): صلة 0.457 [extra_1]
  - Optics (4) (chunk 2، صفحات/شرائح 8–11): صلة 0.298 [main]
  - Optics (4) (chunk 1، صفحات/شرائح 4–7): صلة 0.240 [main]
  - Optics (6) (chunk 4، صفحات/شرائح 8–11): صلة 0.252 [main]
  - Optics (8) (chunk 5، صفحات/شرائح 11–13): صلة 0.111 [main]
  - Optics (7) (1) (chunk 0، صفحات/شرائح 1–3): صلة 0.297 [extra_1]
  - Optics (4) (chunk 3، صفحات/شرائح 11–13): صلة 0.131 [main]
- **الإجابة (بعد):** The angle of deviation of a thin prism is given by the formula d = na - a, where n is the refractive index and a is the apical angle of the prism. The angle of deviation depends on the refractive index as it appears in the formula {{1}}.
- **المرجع:** قبل «• {{1}}Optics (6) — شرائح 6–8» ← بعد «• {{1}}Optics (6) — شريحة 7»
- **الحكم:** ✅ صحيحة (d = a(n−1)) ومن الشريحة الصح

### abd02: ايه هو قانون سنل للانكسار وازاي بنستخدمه؟
- **المقرر:** Geometrical Optics · **البحث الإنجليزي:** `Snell's law refraction` · **النوع:** study_question · **الزمن:** 6.7 ث
- **أعلى صلة:** قبل 0.0512 ← بعد 0.8946
- **المقاطع اللي وصلت للموديل (بعد):**
  - Optics (4) (chunk 1، صفحات/شرائح 4–7): صلة 0.720 [extra_1]
  - Optics (4) (chunk 0، صفحات/شرائح 1–4): صلة 0.895 [extra_1]
  - Optics (7) (1) (chunk 1، صفحات/شرائح 3–5): صلة 0.462 [extra_1]
- **الإجابة (بعد):** قانون سنل للانكسار هو قانون ينص على أن نسبة جيب زاوية السقوط إلى جيب زاوية الانكسار تكون ثابتة {{1}}. نستخدمه لحساب الزوايا عند انتقال الضوء من وسط إلى آخر.
- **المرجع:** قبل «• {{1}}Optics (4) — شرائح 4–11» ← بعد «• {{1}}Optics (4) — شرائح 4–11»
- **الحكم:** ✅ صحيحة بس مختصرة؛ مدى الشرائح فضل كامل لأن الإجابة عربي

### abd03: What is the power of a lens and what is its unit?
- **المقرر:** Geometrical Optics · **البحث الإنجليزي:** `lens power unit` · **النوع:** study_question · **الزمن:** 7.46 ث
- **أعلى صلة:** قبل 0.8013 ← بعد 0.8013
- **المقاطع اللي وصلت للموديل (بعد):**
  - Optics (8) (chunk 1، صفحات/شرائح 5): صلة 0.451 [main]
  - Optics (7) (1) (chunk 6، صفحات/شرائح 14–17): صلة 0.801 [main]
  - Optics (8) (chunk 7، صفحات/شرائح 15–16): صلة 0.476 [main]
  - Optics (8) (chunk 4، صفحات/شرائح 8–11): صلة 0.276 [main]
  - Optics (8) (chunk 9، صفحات/شرائح 19): صلة 0.478 [extra_1]
  - Optics (8) (chunk 6، صفحات/شرائح 13–15): صلة 0.248 [main]
  - Optics (8) (chunk 5، صفحات/شرائح 11–13): صلة 0.208 [main]
  - Optics (9) (chunk 1، صفحات/شرائح 3–6): صلة 0.131 [main]
- **الإجابة (بعد):** The power of a lens is its ability to refract light and it is measured in dioptres. The unit of measurement for the power of lenses is denoted by the abbreviation D {{1}}. One dioptre corresponds to a lens with a focal length of 1 metre, and the dioptres of a lens are inversely proportional to the focal length in metres {{1}}.
- **المرجع:** قبل «• {{1}}Optics (7) (1) — شرائح 11–24» ← بعد «• {{1}}Optics (7) (1) — شريحة 16»
- **الحكم:** ✅ صحيحة ونص الشريحة 16 بالحرف

### abd04: What are the layers of the retina?
- **المقرر:** Human Anatomy and Physiology · **البحث الإنجليزي:** `retina layers anatomy` · **النوع:** study_question · **الزمن:** 8.03 ث
- **أعلى صلة:** قبل 0.9456 ← بعد 0.9456
- **المقاطع اللي وصلت للموديل (بعد):**
  - Ocular Anatomy 2 (chunk 3، صفحات/شرائح 17–20): صلة 0.946 [main]
  - retina (chunk 0، صفحات/شرائح 1–5): صلة 0.870 [main]
  - retina (chunk 2، صفحات/شرائح 7–10): صلة 0.699 [main]
  - Ocular Anatomy 2 (chunk 4، صفحات/شرائح 20–24): صلة 0.523 [main]
  - cornea_sclera-2 (chunk 0، صفحات/شرائح 1–3): صلة 0.635 [extra_1]
  - introduction. (chunk 2، صفحات/شرائح 8–10): صلة 0.399 [extra_1]
  - Ocular Anatomy 2 (chunk 2، صفحات/شرائح 8–16): صلة 0.432 [extra_1]
  - introduction. (chunk 1، صفحات/شرائح 5–7): صلة 0.430 [extra_1]
- **الإجابة (بعد):** The retina consists of 10 layers. The most important three layers are: the pigmented layer, the nervous layer, and the photoreceptor layer. The photoreceptor layer contains rods and cones which respond to light {{1}}.
- **المرجع:** قبل «• {{1}}retina — ص 7–12» ← بعد «• {{1}}retina — ص 12»
- **الحكم:** ❌ غلط: «pigmented/nervous/photoreceptor». القايمة الصح (photoreceptor/bipolar/ganglion) مقطوعة بين مقطعين؛ هتتصلح بعد إعادة الرفع

### abd05: ايه وظيفة القرنية وطبقاتها؟
- **المقرر:** Human Anatomy and Physiology · **البحث الإنجليزي:** `cornea layers function` · **النوع:** study_question · **الزمن:** 6.72 ث
- **أعلى صلة:** قبل 0.2263 ← بعد 0.9024
- **المقاطع اللي وصلت للموديل (بعد):**
  - cornea_sclera-2 (chunk 0، صفحات/شرائح 1–3): صلة 0.902 [extra_1]
  - Ocular Anatomy 2 (chunk 2، صفحات/شرائح 8–16): صلة 0.217 [extra_1]
- **الإجابة (بعد):** وظيفة القرنية تشمل السماح بدخول الضوء إلى العين بسبب شفافيتها، وهي أهم وسيلة مُتَّبعة في العين لتركيز الصورة على الشبكية. كما أن انحناءها المنتظم يؤدي إلى تكوين صور حادة على الشبكية {{1}}.
- **المرجع:** قبل «• {{1}}cornea_sclera-2 — ص 1–9» ← بعد «• {{1}}cornea_sclera-2 — ص 1–9»
- **الحكم:** ✅ صحيحة من شرح القرنية

### abd06: How is aqueous humour produced and drained?
- **المقرر:** Human Anatomy and Physiology · **البحث الإنجليزي:** `aqueous humor production drainage` · **النوع:** study_question · **الزمن:** 6.72 ث
- **أعلى صلة:** قبل 0.7897 ← بعد 0.877
- **المقاطع اللي وصلت للموديل (بعد):**
  - Ocular Anatomy 3 (chunk 1، صفحات/شرائح 2–10): صلة 0.209 [main]
  - cornea_sclera-2 (chunk 3، صفحات/شرائح 11–12): صلة 0.877 [extra_1]
  - introduction. (chunk 1، صفحات/شرائح 5–7): صلة 0.269 [main]
- **الإجابة (بعد):** Aqueous humor is produced by diffusion and active transport from the plasma in the ciliary body {{1}}. It is reabsorbed into the venous system by the canal of Schlemm {{1}}. Increased production or decreased drainage leads to increased intraocular pressure {{1}}.
- **المرجع:** قبل «• {{1}}cornea_sclera-2 — ص 10–12» ← بعد «• {{1}}cornea_sclera-2 — ص 12»
- **الحكم:** ✅ صحيحة

### abd07: What is the difference between sterilization and disinfection?
- **المقرر:** Microbiology · **البحث الإنجليزي:** `difference between sterilization and disinfection` · **النوع:** study_question · **الزمن:** 8.26 ث
- **أعلى صلة:** قبل 0.9141 ← بعد 0.925
- **المقاطع اللي وصلت للموديل (بعد):**
  - (8) Sterilization and disinfection (chunk 0، صفحات/شرائح 1–6): صلة 0.925 [extra_1]
  - Sterilization and disinfection of microorganism (chunk 0، صفحات/شرائح -): صلة 0.761 [extra_1]
- **الإجابة (بعد):** Sterilization is the complete destruction of all microbes, while disinfection is the killing of pathogens on objects {{1}}. Sterilization involves physical or chemical methods to eliminate all microorganisms, including bacteria, viruses, and fungi. Disinfection, on the other hand, specifically targets the elimination of harmful pathogens such as bacteria and viruses but may not necessarily kill all types of microorganisms present {{1}}.
- **المرجع:** قبل «• {{1}}(8) Sterilization and disinfection — شرائح 1–10» ← بعد «• {{1}}(8) Sterilization and disinfection — شريحة 2»
- **الحكم:** ✅ صحيحة (التعريفين من الشريحة 2)

### abd08: ايه الفرق بين التعقيم والتطهير؟
- **المقرر:** Microbiology · **البحث الإنجليزي:** `sterilization vs disinfection` · **النوع:** study_question · **الزمن:** 8.15 ث
- **أعلى صلة:** قبل 0.0047 ← بعد 0.9408
- **المقاطع اللي وصلت للموديل (بعد):**
  - (8) Sterilization and disinfection (chunk 0، صفحات/شرائح 1–6): صلة 0.941 [extra_1]
  - Sterilization and disinfection of microorganism (chunk 0، صفحات/شرائح -): صلة 0.933 [extra_1]
- **الإجابة (بعد):** التعقيم هو تدمير كامل لجميع الميكروبات، بينما التطهير هو قتل المسببات المرضية على الأشياء {{1}}. التعقيم يشمل جميع أنواع الميكروبات بما في ذلك البكتيريا والفيروسات والفطريات، بينما التطهير يركز فقط على القضاء على المسببات المرضية مثل البكتيريا والفيروسات {{1}}.
- **المرجع:** قبل «• {{1}}(8) Sterilization and disinfection — شرائح 1–10» ← بعد «• {{1}}(8) Sterilization and disinfection — شرائح 1–10»
- **الحكم:** ✅ صحيحة. في تشغيلة الصبح كانت مكررة بقالب «يُعرَّف…بأنه»، وفي دي لأ (الـgreedy مش ثابت 100% بين التشغيلات)

### abd09: What are the conditions used in an autoclave?
- **المقرر:** Microbiology · **البحث الإنجليزي:** `autoclave conditions` · **النوع:** study_question · **الزمن:** 7.33 ث
- **أعلى صلة:** قبل 0.0876 ← بعد 0.1201
- **المقاطع اللي وصلت للموديل (بعد):**
  - (8) Sterilization and disinfection (chunk 4، صفحات/شرائح 26–31): صلة 0.120 [extra_1]
- **الإجابة (بعد):** The conditions used in an autoclave are high pressure and temperature. {{1}} The specific conditions mentioned are 3-4 hours at 60°C with high pressure, using CO2 or freon to reduce explosions. {{1}}
- **المرجع:** قبل «• {{1}}(8) Sterilization and disinfection — شرائح 19–31» ← بعد «• {{1}}(8) Sterilization and disinfection — شريحة 30»
- **الحكم:** ❌ مضللة: شروط Ethylene Oxide اتقدّمت كـautoclave عادي. الملف مافيهوش تعقيم بالبخار؛ الصفحة الدقيقة (شريحة 30) بتكشف ده للطالب

### abd10: What is the difference between the cell wall of Gram positive and Gram negative bacteria?
- **المقرر:** Microbiology · **البحث الإنجليزي:** `Gram positive vs Gram negative bacteria cell wall structure` · **النوع:** study_question · **الزمن:** 6.37 ث
- **أعلى صلة:** قبل 0.2966 ← بعد 0.3968
- **المقاطع اللي وصلت للموديل (بعد):**
  - (3) Bacterial Classification (chunk 0، صفحات/شرائح 1–3): صلة 0.397 [extra_1]
- **الإجابة (بعد):** The difference between the cell wall of Gram positive and Gram negative bacteria is that Gram positive bacteria have a thick peptidoglycan layer in their cell walls, while Gram negative bacteria have a thin peptidoglycan layer {{1}}.
- **المرجع:** قبل «• {{1}}(3) Bacterial Classification — شرائح 1–17» ← بعد «• {{1}}(3) Bacterial Classification — شريحة 2»
- **الحكم:** ✅ صحيحة (peptidoglycan)، بس جزء منها من معرفة الموديل

### abd11: What are the common bacterial causes of conjunctivitis?
- **المقرر:** Microbiology · **البحث الإنجليزي:** `common bacterial causes of conjunctivitis` · **النوع:** study_question · **الزمن:** 8.68 ث
- **أعلى صلة:** قبل 0.0831 ← بعد 0.4593
- **المقاطع اللي وصلت للموديل (بعد):**
  - (13) Eye infections (chunk 1، صفحات/شرائح 5–11): صلة 0.109 [extra_1]
  - Ocular pathogenic bacteria (chunk 0، صفحات/شرائح -): صلة 0.459 [extra_1]
- **الإجابة (بعد):** The common bacterial causes of conjunctivitis are Staphylococcus aureus, Staphylococcus epidermidis, Pseudomonas aeruginosa, Proteus mirabilis, Neisseria gonorrhoeae, and Haemophilus influenzae {{1}}.
- **المرجع:** قبل «• {{1}}(13) Eye infections — شرائح 1–11» ← بعد «• {{1}}(13) Eye infections — شريحة 8»
- **الحكم:** ⚠️ القايمة من شريحة blepharitis (8)، ومعاها إضافات من الموديل

### abd12: What is the difference between sterilization and disinfection?
- **المقرر:** Geometrical Optics · **البحث الإنجليزي:** `difference between sterilization and disinfection` · **النوع:** study_question · **الزمن:** 11.19 ث
- **أعلى صلة:** قبل 0.0 ← بعد 0.0
- **المقاطع اللي وصلت للموديل (بعد):** مفيش، فالسؤال برّه المادة
- **الإجابة (بعد):** Sterilization and disinfection are both methods used to eliminate microorganisms, but they differ in their level of effectiveness. Sterilization is the process of completely eliminating all forms of microbial life, including bacteria, viruses, fungi, and spores. It involves using physical or chemical agents that can destroy even the most resistant organisms. Examples of sterilization methods include autoclaving (using high-pressure steam), dry heat, radiation, and filtration.  On the other hand, disinfection refers to reducing the number of pathogenic microorganisms on surfaces or objects to a safe level, as determined by public health standards. Disinfection does not necessarily kill all types of microbes, especially bacterial spores. Common disinfectants include alcohol-based solutions, chlorine compounds, hydrogen peroxide, and quaternary ammonium compounds. These substances effective
- **المرجع:** قبل «—» ← بعد «—»
- **مع سطر «برّه المادة» من الموديل (التجربة):** Sterilization and disinfection are both methods used to eliminate microorganisms, but they differ in their level of effectiveness. Sterilization is a process that completely eliminates all forms of microbial life, including bacteria, viruses, fungi, and spores. It involves the use of high temperatur
- **الحكم:** برّه المقرر: إجابة عامة صح

### abd13: ايه الفرق بين التعقيم والتطهير؟
- **المقرر:** Geometrical Optics · **البحث الإنجليزي:** `sterilization vs disinfection` · **النوع:** study_question · **الزمن:** 5.33 ث
- **أعلى صلة:** قبل 0.0 ← بعد 0.0
- **المقاطع اللي وصلت للموديل (بعد):** مفيش، فالسؤال برّه المادة
- **الإجابة (بعد):** التعقيم هو إزالة أو تدمير الميكروبات من السطح، بينما التطهير هو إزالة الميكروبات من السطح. التعقيم يُستخدم عادةً في البيئات الطبية، بينما التطهير يُستخدم في البيئات المنزلية.
- **المرجع:** قبل «—» ← بعد «—»
- **مع سطر «برّه المادة» من الموديل (التجربة):** الفرق بين التعقيم والتطهير هو أن التعقيم يقضي على جميع الكائنات الحية الدقيقة، بينما التطهير يقضي فقط على الكائنات الحية الدقيقة التي يمكن أن تسبب الأمراض.
- **الحكم:** ⚠️ برّه المقرر: إجابة ضعيفة، بتعرّف الاتنين تقريبًا بنفس التعريف ومابتفرّقش بينهم بوضوح

### abd14: What is Snell's law?
- **المقرر:** Human Anatomy and Physiology · **البحث الإنجليزي:** `Snell's law` · **النوع:** study_question · **الزمن:** 6.36 ث
- **أعلى صلة:** قبل 0.0005 ← بعد 0.0005
- **المقاطع اللي وصلت للموديل (بعد):** مفيش، فالسؤال برّه المادة
- **الإجابة (بعد):** Snell's law is a fundamental principle in optics that describes the relationship between the angles of incidence and refraction when light passes through the interface between two different media. It states that the ratio of the sines of these angles is equal to the ratio of the velocities of light in each medium, or equivalently, the inverse ratio of their refractive indices.
- **المرجع:** قبل «—» ← بعد «—»
- **مع سطر «برّه المادة» من الموديل (التجربة):** Snell's law is a fundamental principle in optics that describes the relationship between the angles of incidence and refraction when light passes through the interface between two different media. It states that the ratio of the sines of these angles is equal to the ratio of the velocities of light 
- **الحكم:** برّه المقرر: إجابة عامة صح

## الخلاصة
- **جوه المقرر (11 سؤال):** 8 صح، و1 فيها خلط (أسباب الـconjunctivitis من شريحة blepharitis)، و2 غلط: الشبكية (المقطع مقطوع، والتقطيع الجديد بيصلّحها بعد إعادة الرفع)، والـautoclave (المحتوى ناقص). **برّه المقرر (3):** 2 كويسين، و1 ضعيف (abd13).
- **الصفحة الدقيقة:** اشتغلت في 8 من 11. الـ3 الباقيين إجاباتهم عربي، ففضلوا بالمدى كله زي ما هو مقصود.
- **العزل:** صفر مقاطع من برّه المقرر.
- **التريس:** بقى بيسجّل الدرجة اللي اتقرر بيها. الـautoclave مثلًا: 0.120 من البحث الإنجليزي (`extra_1`)، بدل 0.0876 اللي كانت ظاهرة.
- **الأسئلة اللي برّه المقرر (12–14):** الموديل لوحده ماكتبش السطر، فبقرارك الكود هو اللي بيحطه دلوقتي، ومحتاج جولة قياس قصيرة.
