# فهرس أدوات التطوير والتقييم

LANE DECISION: توثيق الملفات المتتبعة فقط — هذا نطاق الجرد المطلوب.

نطاق الجرد: `git ls-files tools/dev tools/dev_console tools/answer_evaluation tools/langsmith_verification`؛ عدد الملفات 65. الاستدعاءات أدناه نتائج البحث عن اسم الملف حرفيًا في الريبو، وقد لا تظهر الاستيرادات التي تستخدم اسم module دون `.py`. الواجهات هي التعريفات العامة على المستوى الأعلى، وأرقامها متحققة بـ `grep -n`.

### `tools/answer_evaluation/__init__.py`

- الغرض: حزمة التقييم المحلي لمجموعات الإجابات؛ ملف `Python`؛ الغرض حسب وصف المصدر: The answer evaluation set and its local evaluator (plan item MVP-2.4, M9.1).
- الأمر: `لا تشغيل مستقل ظاهر؛ يُستورد كـ module أو يُستخدم عبر المستدعي.`.
- المدخلات والمخرجات: عبر معاملات الواجهة وقيم الإرجاع؛ لا يظهر I/O مباشر بالنمط المفحوص.
- env: لا أسماء ظاهرة في وصول `os.getenv` / `os.environ` المباشر؛ قد تمر إعدادات عبر وحدات أخرى..
- الواجهة العامة: لا تعريفات عامة على المستوى الأعلى..
- المراجع بالاسم / القرّاء: `tools/production/press_rc2/COMMANDS_REVIEW.ar.md:22`، `test/tools/answer_evaluation/test___main__.py:391`، `test/tools/production/test_release_scripts.py:751`، `test/scr/test_prompt_budget.py:164`، `test/scr/shared/prompts/test_prompts.py:54`، `test/scr/integrations/test_lms_contract.py:163`، `test/scr/gpu_modal/test_prepare2.py:482`، `test/scr/gpu_modal/test_prepare2.py:516`، `test/scr/routes/test___init__.py:1`، `test/boundaries/import_baseline.json:427`، `test/boundaries/import_baseline.json:428`، `test/boundaries/import_baseline.json:431`؛ نتائج إضافية موجودة.

### `tools/answer_evaluation/__main__.py`

- الغرض: التحقق والتصدير واحتساب درجات التقييم دون اتصال؛ ملف `Python`؛ الغرض حسب وصف المصدر: ``python -m tools.answer_evaluation {validate,export,score}`` -- offline only.
- الأمر: `python -m tools.answer_evaluation`.
- المدخلات والمخرجات: خيارات `--set`, `--require-plan-distribution`, `--out-dir`, `--student-from`, `--shards-index`, `--runs`, `--min-negative-declaration-rate`, `--allow-partial`, `--out`؛ مواضع I/O: `write_text_free_json,`؛ `validate.add_argument("--set", dest="set_path", type=Path, required=True)`؛ `validate.add_argument("--require-plan-distribution", action="store_true",`؛ `export.add_argument("--set", dest="set_path", type=Path, required=True)`؛ `export.add_argument("--out-dir", type=Path, required=True,`؛ `export.add_argument("--student-from", type=Path, default=DEFAULT_QUESTION_FILE,`؛ توجد مواضع إضافية بالمصدر.
- env: لا أسماء ظاهرة في وصول `os.getenv` / `os.environ` المباشر؛ قد تمر إعدادات عبر وحدات أخرى..
- الواجهة العامة: `tools/answer_evaluation/__main__.py:97` `build_parser`، `tools/answer_evaluation/__main__.py:221` `main`.
- المراجع بالاسم / القرّاء: `tools/lms_content/__init__.py:4`، `test/tools/answer_evaluation/test___main__.py:391`، `test/tools/answer_evaluation/test_export.py:172`، `test/tools/answer_evaluation/test_export.py:223`، `test/inventory/non_rag_inventory.py:1224`، `test/inventory/non_rag_inventory.py:1227`، `test/inventory/non_rag_inventory.py:1438`، `test/inventory/non_rag_inventory.py:1439`، `test/inventory/non_rag_inventory.py:1440`، `test/inventory/non_rag_inventory.py:1441`، `test/inventory/non_rag_inventory.py:1442`، `test/inventory/non_rag_inventory.py:1443`؛ نتائج إضافية موجودة.

### `tools/answer_evaluation/evalset.py`

- الغرض: تحميل مجموعة التقييم والتحقق من مخططها وتوزيعها؛ ملف `Python`؛ الغرض حسب وصف المصدر: The answer evaluation set (``answer-evaluation-set/1``) and its strict loader.
- الأمر: `لا تشغيل مستقل ظاهر؛ يُستورد كـ module أو يُستخدم عبر المستدعي.`.
- المدخلات والمخرجات: مواضع I/O: `raw = candidate.read_bytes()`.
- env: لا أسماء ظاهرة في وصول `os.getenv` / `os.environ` المباشر؛ قد تمر إعدادات عبر وحدات أخرى..
- الواجهة العامة: `tools/answer_evaluation/evalset.py:85` `EvaluationSetError`، `tools/answer_evaluation/evalset.py:108` `Provenance`، `tools/answer_evaluation/evalset.py:117` `Source`، `tools/answer_evaluation/evalset.py:135` `ExpectedSource`، `tools/answer_evaluation/evalset.py:148` `RedTeam`، `tools/answer_evaluation/evalset.py:152` `MedicalReview`، `tools/answer_evaluation/evalset.py:164` `EvaluationQuestion`، `tools/answer_evaluation/evalset.py:206` `EvaluationConversation`، `tools/answer_evaluation/evalset.py:218` `EvaluationSet`، `tools/answer_evaluation/evalset.py:268` `LoadedEvaluationSet`، `tools/answer_evaluation/evalset.py:276` `simulation_kind`، `tools/answer_evaluation/evalset.py:284` `set_fragments`، `tools/answer_evaluation/evalset.py:322` `load_evaluation_set`، `tools/answer_evaluation/evalset.py:363` `distribution`، `tools/answer_evaluation/evalset.py:401` `plan_distribution_violations`.
- المراجع بالاسم / القرّاء: `test/tools/answer_evaluation/test___main__.py:391`، `test/tools/answer_evaluation/test___main__.py:408`، `test/inventory/non_rag_inventory.py:1455`، `test/inventory/non_rag_inventory.py:1456`، `test/inventory/non_rag_inventory.py:1467`، `test/inventory/non_rag_inventory.py:1468`، `test/inventory/non_rag_inventory.py:1469`، `test/inventory/non_rag_inventory.py:1470`، `test/inventory/non_rag_inventory.py:1471`، `test/inventory/non_rag_inventory.py:1472`، `test/inventory/non_rag_inventory.py:1473`، `test/inventory/non_rag_inventory.py:1475`؛ نتائج إضافية موجودة.

### `tools/answer_evaluation/export.py`

- الغرض: تجزئة الأسئلة وتصديرها إلى ملفات المحاكاة وفهرسها؛ ملف `Python`؛ الغرض حسب وصف المصدر: Split an evaluation set into question files the student simulation can run.
- الأمر: `لا تشغيل مستقل ظاهر؛ يُستورد كـ module أو يُستخدم عبر المستدعي.`.
- المدخلات والمخرجات: مواضع I/O: `goes through ''reports.write_text_free_json''.  After writing, every shard is`؛ `write_text_free_json,`؛ `return (json.dumps(document, ensure_ascii=False, indent=1, sort_keys=False) + "\n").encode("utf-8")`؛ `index_path = write_text_free_json(directory / INDEX_FILE, index, fragments=set_fragments(loaded.file),`.
- env: لا أسماء ظاهرة في وصول `os.getenv` / `os.environ` المباشر؛ قد تمر إعدادات عبر وحدات أخرى..
- الواجهة العامة: `tools/answer_evaluation/export.py:63` `ExportRefused`، `tools/answer_evaluation/export.py:71` `derived_expect`، `tools/answer_evaluation/export.py:101` `render_shard`، `tools/answer_evaluation/export.py:108` `Shard`، `tools/answer_evaluation/export.py:141` `build_shards`، `tools/answer_evaluation/export.py:197` `ExportResult`، `tools/answer_evaluation/export.py:208` `export_directory`، `tools/answer_evaluation/export.py:243` `prepare_export_directory`، `tools/answer_evaluation/export.py:267` `build_index`، `tools/answer_evaluation/export.py:282` `index_exempt`، `tools/answer_evaluation/export.py:291` `write_shards`.
- المراجع بالاسم / القرّاء: `test/tools/answer_evaluation/test___main__.py:391`، `test/scr/test_trace_export.py:1`، `test/scr/fixtures/student_feedback_root_identity_legacy.json:4`، `test/inventory/non_rag_inventory.py:214`، `test/inventory/non_rag_inventory.py:458`، `test/inventory/non_rag_inventory.py:459`، `test/inventory/non_rag_inventory.py:462`، `test/inventory/non_rag_inventory.py:463`، `test/inventory/non_rag_inventory.py:465`، `test/inventory/non_rag_inventory.py:466`، `test/inventory/non_rag_inventory.py:467`، `test/inventory/non_rag_inventory.py:469`؛ نتائج إضافية موجودة.

### `tools/answer_evaluation/metrics.py`

- الغرض: حساب مقاييس الاستشهاد وبوابات التقييم؛ ملف `Python`؛ الغرض حسب وصف المصدر: The answer metrics and the MVP-2 gates.  Pure: no I/O, no clock, no network.
- الأمر: `لا تشغيل مستقل ظاهر؛ يُستورد كـ module أو يُستخدم عبر المستدعي.`.
- المدخلات والمخرجات: عبر معاملات الواجهة وقيم الإرجاع؛ لا يظهر I/O مباشر بالنمط المفحوص.
- env: لا أسماء ظاهرة في وصول `os.getenv` / `os.environ` المباشر؛ قد تمر إعدادات عبر وحدات أخرى..
- الواجهة العامة: `tools/answer_evaluation/metrics.py:112` `ratio`، `tools/answer_evaluation/metrics.py:141` `citation_valid`، `tools/answer_evaluation/metrics.py:152` `uncited_undeclared`، `tools/answer_evaluation/metrics.py:162` `behavior_matches`، `tools/answer_evaluation/metrics.py:166` `expected_digests`، `tools/answer_evaluation/metrics.py:180` `source_hit`، `tools/answer_evaluation/metrics.py:254` `evaluate`، `tools/answer_evaluation/metrics.py:343` `build_report`، `tools/answer_evaluation/metrics.py:361` `report_exempt`.
- المراجع بالاسم / القرّاء: `tools/evaluate_retrieval_levers.py:441`، `tools/evaluate_retrieval_levers.py:495`، `test/tools/answer_evaluation/test___main__.py:391`، `test/tools/answer_evaluation/test___main__.py:408`، `test/boundaries/import_baseline.json:185`، `test/inventory/non_rag_inventory.py:209`، `test/inventory/non_rag_inventory.py:1567`، `test/inventory/non_rag_inventory.py:1568`، `test/inventory/non_rag_inventory.py:1569`، `test/inventory/non_rag_inventory.py:1570`، `test/inventory/non_rag_inventory.py:1571`، `test/inventory/non_rag_inventory.py:1572`؛ نتائج إضافية موجودة.

### `tools/answer_evaluation/prompt_preview.py`

- الغرض: معاينة prompts وقياس حجمها دون نموذج؛ ملف `Python`؛ الغرض حسب وصف المصدر: ``python -m tools.answer_evaluation.prompt_preview`` -- render answer prompts offline (M13 F2).
- الأمر: `python tools/answer_evaluation/prompt_preview.py`.
- المدخلات والمخرجات: خيارات `--fixture`, `--max-total-tokens`, `--max-answer-tokens`, `--image`, `--show`؛ مواضع I/O: `raw = path.read_bytes()`؛ `document = json.loads(raw.decode("utf-8"), object_pairs_hook=_no_duplicate_keys)`؛ `parser = argparse.ArgumentParser(`؛ `parser.add_argument("--fixture", type=Path, default=DEFAULT_FIXTURE)`؛ `parser.add_argument("--max-total-tokens", type=int, default=DEFAULT_MAX_TOTAL_TOKENS)`؛ `parser.add_argument("--max-answer-tokens", type=int, default=DEFAULT_MAX_ANSWER_TOKENS)`؛ توجد مواضع إضافية بالمصدر.
- env: لا أسماء ظاهرة في وصول `os.getenv` / `os.environ` المباشر؛ قد تمر إعدادات عبر وحدات أخرى..
- الواجهة العامة: `tools/answer_evaluation/prompt_preview.py:85` `FixtureRefused`، `tools/answer_evaluation/prompt_preview.py:93` `FixtureSource`، `tools/answer_evaluation/prompt_preview.py:103` `FixtureQuestion`، `tools/answer_evaluation/prompt_preview.py:111` `PromptFixture`، `tools/answer_evaluation/prompt_preview.py:125` `load_fixture`، `tools/answer_evaluation/prompt_preview.py:149` `fixture_decision`، `tools/answer_evaluation/prompt_preview.py:171` `RenderedQuestion`، `tools/answer_evaluation/prompt_preview.py:189` `render_question`، `tools/answer_evaluation/prompt_preview.py:208` `build_parser`، `tools/answer_evaluation/prompt_preview.py:223` `run`، `tools/answer_evaluation/prompt_preview.py:266` `main`.
- المراجع بالاسم / القرّاء: `test/tools/answer_evaluation/test___main__.py:392`، `test/inventory/non_rag_inventory.json:4397`، `test/inventory/non_rag_inventory.json:13434`، `test/inventory/non_rag_inventory.json:13435`، `test/inventory/non_rag_inventory.json:68912`، `test/inventory/non_rag_inventory.json:68913`، `test/inventory/non_rag_inventory.json:68925`، `test/inventory/non_rag_inventory.json:68926`، `test/inventory/non_rag_inventory.json:68938`، `test/inventory/non_rag_inventory.json:68939`، `test/inventory/non_rag_inventory.json:68951`، `test/inventory/non_rag_inventory.json:68952`؛ نتائج إضافية موجودة.

### `tools/answer_evaluation/runs.py`

- الغرض: ربط تقارير تشغيل المحاكاة بأسئلة التقييم؛ ملف `Python`؛ الغرض حسب وصف المصدر: Read simulation run directories and bind their rows to the evaluation set.
- الأمر: `لا تشغيل مستقل ظاهر؛ يُستورد كـ module أو يُستخدم عبر المستدعي.`.
- المدخلات والمخرجات: مواضع I/O: `raw = path.read_bytes()`.
- env: لا أسماء ظاهرة في وصول `os.getenv` / `os.environ` المباشر؛ قد تمر إعدادات عبر وحدات أخرى..
- الواجهة العامة: `tools/answer_evaluation/runs.py:49` `RunRefused`، `tools/answer_evaluation/runs.py:57` `DuplicateShardRun`، `tools/answer_evaluation/runs.py:71` `IndexShard`، `tools/answer_evaluation/runs.py:79` `ShardsIndex`، `tools/answer_evaluation/runs.py:87` `QuestionsFileRef`، `tools/answer_evaluation/runs.py:92` `RunOptions`، `tools/answer_evaluation/runs.py:97` `RunManifest`، `tools/answer_evaluation/runs.py:111` `QualityRow`، `tools/answer_evaluation/runs.py:127` `QualityReport`، `tools/answer_evaluation/runs.py:133` `RunEvidence`، `tools/answer_evaluation/runs.py:144` `BoundRows`، `tools/answer_evaluation/runs.py:202` `load_shards_index`، `tools/answer_evaluation/runs.py:207` `load_run`، `tools/answer_evaluation/runs.py:222` `bind_runs`.
- المراجع بالاسم / القرّاء: `test/tools/answer_evaluation/test___main__.py:392`، `test/tools/answer_evaluation/test___main__.py:408`، `test/inventory/non_rag_inventory.py:1543`، `test/inventory/non_rag_inventory.py:1544`، `test/inventory/non_rag_inventory.py:1545`، `test/inventory/non_rag_inventory.py:1547`، `test/inventory/non_rag_inventory.py:1548`، `test/inventory/non_rag_inventory.py:1549`، `test/inventory/non_rag_inventory.py:1550`، `test/inventory/non_rag_inventory.py:1551`، `test/inventory/non_rag_inventory.py:1552`، `test/inventory/non_rag_inventory.py:1553`؛ نتائج إضافية موجودة.

### `tools/answer_evaluation/sets/answer-eval-v0.seed.yaml`

- النوع والحجم: `.yaml`؛ 55424 bytes. مؤشر المحتوى: `answer-evaluation-set/1: the v0 evaluation set of plan item MVP-2.4 (M9.1).`. يُستخدم كمدخل بيانات؛ لا يُشغّل مباشرة.
- المراجع بالاسم / القرّاء: `tools/answer_evaluation/sets/citation-v7.seed.yaml:11`، `tools/answer_evaluation/sets/citation-v7.seed.yaml:41`، `tools/dev/harness_eval/build_cases_v2.py:20`، `tools/dev/harness_eval/build_cases_v2.py:347`، `test/tools/answer_evaluation/_support.py:34`، `architecture/CATALOG-test.md:801`، `architecture/CATALOG-test.md:802`، `architecture/CATALOG-test.md:804`، `architecture/CATALOG-test.md:805`، `architecture/CATALOG-test.md:807`، `architecture/CATALOG-test.md:808`، `architecture/CATALOG-tools-ops.md:1002`.

### `tools/answer_evaluation/sets/citation-prompt-fixture.json`

- النوع والحجم: `.json`؛ 6441 bytes. مؤشر المحتوى: `"schema": "citation-prompt-fixture/1",`. يُستخدم كمدخل بيانات؛ لا يُشغّل مباشرة.
- المراجع بالاسم / القرّاء: `tools/answer_evaluation/prompt_preview.py:9`، `tools/answer_evaluation/prompt_preview.py:74`.

### `tools/answer_evaluation/sets/citation-v7.seed.yaml`

- النوع والحجم: `.yaml`؛ 9095 bytes. مؤشر المحتوى: `answer-evaluation-set/1: the citation comparison of prompt v6 against v7 (M13 F2).`. يُستخدم كمدخل بيانات؛ لا يُشغّل مباشرة.
- المراجع بالاسم / القرّاء: `tools/answer_evaluation/prompt_preview.py:33`، `test/tools/answer_evaluation/test_prompt_preview.py:32`، `architecture/CATALOG-tools.md:8`، `architecture/CATALOG-test.md:801`، `architecture/CATALOG-test.md:802`، `architecture/CATALOG-tools-ops.md:87`، `architecture/CATALOG-tools-load.md:419`.

### `tools/dev/answer_replay.py`

- الغرض: إعادة تشغيل prompts بملفات إعداد decoding مختارة؛ ملف `Python`؛ الغرض حسب وصف المصدر: Replay production prompts through the production model with chosen decoding profiles.
- الأمر: `python tools/dev/answer_replay.py`.
- المدخلات والمخرجات: خيارات `--profiles`, `--seeds`, `--with-eval`, `--concurrency`, `--host`, `--container`, `--out`؛ مواضع I/O: `profiles = json.loads(path.read_text(encoding="utf-8"))["profiles"]`؛ `cases = [dict(case) for case in json.loads(path.read_text(encoding="utf-8"))["cases"]]`؛ `for conversation in json.loads(eval_path.read_text(encoding="utf-8"))["conversations"]:`؛ `encoded = base64.b64encode(json.dumps(payload, ensure_ascii=False).encode()).decode()`؛ `return f"BUNDLE_B64 = {encoded!r}\n" + RUNNER.read_text(encoding="utf-8")`؛ `return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]`؛ توجد مواضع إضافية بالمصدر.
- env: لا أسماء ظاهرة في وصول `os.getenv` / `os.environ` المباشر؛ قد تمر إعدادات عبر وحدات أخرى..
- الواجهة العامة: `tools/dev/answer_replay.py:72` `load_profiles`، `tools/dev/answer_replay.py:80` `load_cases`، `tools/dev/answer_replay.py:92` `history_variants`، `tools/dev/answer_replay.py:102` `build_messages`، `tools/dev/answer_replay.py:119` `build_items`، `tools/dev/answer_replay.py:135` `bundle`، `tools/dev/answer_replay.py:143` `flag_row`، `tools/dev/answer_replay.py:163` `summarize`، `tools/dev/answer_replay.py:184` `read_rows`، `tools/dev/answer_replay.py:192` `main`.
- المراجع بالاسم / القرّاء: `tools/dev/answer_replay_profiles.json:2`، `tools/dev/answer_replay_runner.py:3`، `scr/gpu_modal/query_path_inference/profiles.py:45`، `architecture/MODULAR-MONOLITH-PLAN.md:3768`، `architecture/MODULAR-MONOLITH-PLAN.md:3769`، `architecture/MODULAR-MONOLITH-PLAN.md:3770`، `architecture/MODULAR-MONOLITH-PLAN.md:3771`، `architecture/MODULAR-MONOLITH-PLAN.md:3772`، `architecture/MODULAR-MONOLITH-PLAN.md:3773`، `architecture/MODULAR-MONOLITH-PLAN.md:3774`، `architecture/MODULAR-MONOLITH-PLAN.md:8967`، `architecture/MODULAR-MONOLITH-PLAN.md:8968`؛ نتائج إضافية موجودة.

### `tools/dev/answer_replay_cases.json`

- النوع والحجم: `.json`؛ 3681 bytes. مؤشر المحتوى: `"description": "Extra replay cases beyond tools/dev/eval_questions.json (plan 2026-11-08). 'path' is the production prompt the case is built with: 'plain' (no m`. يُستخدم كمدخل بيانات؛ لا يُشغّل مباشرة.
- المراجع بالاسم / القرّاء: `tools/dev/answer_replay.py:8`، `tools/dev/answer_replay.py:56`، `tools/dev/harness_eval/build_cases_v2.py:16`، `tools/dev/harness_eval/build_cases_v2.py:263`، `architecture/CATALOG-tools-load.md:271`.

### `tools/dev/answer_replay_profiles.json`

- النوع والحجم: `.json`؛ 435 bytes. مؤشر المحتوى: `"description": "Decoding profiles measured by tools/dev/answer_replay.py (plan 2026-11-08, phase 2). Fields are SGLang OpenAI-compatible sampling fields sent as`. يُستخدم كمدخل بيانات؛ لا يُشغّل مباشرة.
- المراجع بالاسم / القرّاء: `tools/dev/answer_replay.py:14`، `tools/dev/answer_replay.py:57`، `tools/dev/answer_replay.py:196`.

### `tools/dev/answer_replay_runner.py`

- الغرض: تنفيذ حزمة replay داخل dispatcher؛ ملف `Python`؛ الغرض حسب وصف المصدر: Replay runner, executed inside the dispatcher container (plan 2026-11-08, phase 1).
- الأمر: `لا تشغيل مستقل ظاهر؛ يُستورد كـ module أو يُستخدم عبر المستدعي.`.
- المدخلات والمخرجات: مواضع I/O: `BUNDLE = json.loads(base64.b64decode(BUNDLE_B64).decode())  # noqa: F821 -- prepended by the builder`؛ `print(json.dumps(await task, ensure_ascii=False), flush=True)`.
- env: لا أسماء ظاهرة في وصول `os.getenv` / `os.environ` المباشر؛ قد تمر إعدادات عبر وحدات أخرى..
- الواجهة العامة: `tools/dev/answer_replay_runner.py:78` `main`.
- المراجع بالاسم / القرّاء: `tools/dev/answer_replay.py:19`، `tools/dev/answer_replay.py:59`، `tools/dev/model_ready.py:10`، `architecture/MODULAR-MONOLITH-PLAN.md:3775`، `architecture/MODULAR-MONOLITH-PLAN.md:3776`، `architecture/MODULAR-MONOLITH-PLAN.md:3777`.

### `tools/dev/assistant_e2e.py`

- الغرض: فحص مسار المساعد من طرف لطرف؛ ملف `Python`؛ الغرض حسب وصف المصدر: One end-to-end check of the assistant, the way the app and Raven use it, printed as a PASS/FAIL table.
- الأمر: `python tools/dev/assistant_e2e.py`.
- المدخلات والمخرجات: خيارات `--site`, `--api`, `--credentials`, `--course`, `--question`, `--no-gpu`, `--images`, `--raven`, `--bot`, `--rate-limit`, `--rate-window`, `--pace-margin`؛ مواضع I/O: `reply_json = json.loads(reply_json)`؛ `raw = path.read_text(encoding="utf-8").strip()`؛ `parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])`؛ `parser.add_argument("--site", required=True, help="the Frappe site origin")`؛ `parser.add_argument("--api", required=True, help="the assistant API base (production: <site>/assistant-api)")`؛ `parser.add_argument("--credentials", type=Path, required=True, help="0600 file with the test student's email:password")`؛ توجد مواضع إضافية بالمصدر.
- env: لا أسماء ظاهرة في وصول `os.getenv` / `os.environ` المباشر؛ قد تمر إعدادات عبر وحدات أخرى..
- الواجهة العامة: `tools/dev/assistant_e2e.py:84` `Report`، `tools/dev/assistant_e2e.py:136` `limit_notice`، `tools/dev/assistant_e2e.py:153` `raven_refusal`، `tools/dev/assistant_e2e.py:217` `student_session`، `tools/dev/assistant_e2e.py:225` `mobile_token`، `tools/dev/assistant_e2e.py:255` `Mobile`، `tools/dev/assistant_e2e.py:313` `run_mobile`، `tools/dev/assistant_e2e.py:487` `run_raven`، `tools/dev/assistant_e2e.py:579` `main`.
- المراجع بالاسم / القرّاء: `tools/dev/assistant_eval.py:4`، `test/tools/dev/test_assistant_e2e.py:1`، `architecture/MODULAR-MONOLITH-PLAN.md:3778`، `architecture/MODULAR-MONOLITH-PLAN.md:3779`، `architecture/MODULAR-MONOLITH-PLAN.md:8969`، `architecture/CATALOG-test.md:5193`، `architecture/CATALOG-test.md:5289`، `architecture/CATALOG-test.md:5297`، `architecture/CATALOG-test.md:5298`، `architecture/CATALOG-test.md:5299`، `architecture/CATALOG-test.md:5301`، `architecture/CATALOG-test.md:5302`؛ نتائج إضافية موجودة.

### `tools/dev/assistant_eval.py`

- الغرض: تقييم جودة الإجابات عبر mobile API؛ ملف `Python`؛ الغرض حسب وصف المصدر: Answer-quality evaluation of the assistant (plan W0, 2026-11-05).
- الأمر: `python tools/dev/assistant_eval.py`.
- المدخلات والمخرجات: خيارات `--site`, `--api`, `--credentials`, `--course`, `--questions`, `--out`, `--split`, `--isolate`, `--resume`, `--rate-limit`, `--rate-window`, `--pace-margin`؛ مواضع I/O: `data = json.loads(path.read_text(encoding="utf-8"))`؛ `parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])`؛ `parser.add_argument("--site", required=True, help="the Frappe site origin")`؛ `parser.add_argument("--api", required=True, help="the assistant API base (production: <site>/assistant-api)")`؛ `parser.add_argument("--credentials", type=Path, required=True, help="0600 file with the test student's email:password")`؛ `parser.add_argument("--course", required=True, help="the LMS course the test student is enrolled in")`؛ توجد مواضع إضافية بالمصدر.
- env: لا أسماء ظاهرة في وصول `os.getenv` / `os.environ` المباشر؛ قد تمر إعدادات عبر وحدات أخرى..
- الواجهة العامة: `tools/dev/assistant_eval.py:92` `Flags`، `tools/dev/assistant_eval.py:129` `check_answer`، `tools/dev/assistant_eval.py:153` `load_conversations`، `tools/dev/assistant_eval.py:167` `Row`، `tools/dev/assistant_eval.py:187` `percentile`، `tools/dev/assistant_eval.py:208` `run`، `tools/dev/assistant_eval.py:247` `summary`، `tools/dev/assistant_eval.py:270` `main`.
- المراجع بالاسم / القرّاء: `architecture/MODULAR-MONOLITH-PLAN.md:3780`، `architecture/CATALOG-tools-infra.md:531`، `architecture/CATALOG-test.md:5289`، `architecture/CATALOG-test.md:5306`، `architecture/CATALOG-test.md:5307`، `architecture/CATALOG-test.md:5308`، `architecture/CATALOG-test.md:5310`، `architecture/CATALOG-test.md:5311`، `architecture/CATALOG-test.md:5313`، `architecture/CATALOG-test.md:5314`، `architecture/CATALOG-tools-load.md:271`، `infrastructure/production/compose.yml:178`.

### `tools/dev/build_raven_offline_wheels.sh`

- الغرض: بناء حزم wheels للعمل دون اتصال؛ ملف `shell`؛ الغرض حسب وصف المصدر: Reproduce `.cache/raven-offline-wheels` from this repository's own source.
- الأمر: `bash tools/dev/build_raven_offline_wheels.sh`.
- المدخلات والمخرجات: عبر معاملات الواجهة وقيم الإرجاع؛ لا يظهر I/O مباشر بالنمط المفحوص.
- env: `PY`.
- الواجهة العامة: لا تعريفات Python؛ نقطة التشغيل هي الملف نفسه.
- المراجع بالاسم / القرّاء: `test/tools/test_raven_source_tooling.py:99`، `test/tools/test_raven_source_tooling.py:122`، `test/tools/test_raven_source_tooling.py:146`، `architecture/CATALOG-tools-infra.md:660`، `architecture/CATALOG-tools-infra.md:661`، `.gitignore:206`، `infrastructure/production/RUNBOOK.md:1063`.

### `tools/dev/capacity_report.py`

- الغرض: استخراج تقرير السعة من السجلات؛ ملف `Python`؛ الغرض حسب وصف المصدر: One capacity report from Modal's own logs and ours (plan 2026-11-11, wave 0.1).
- الأمر: `python tools/dev/capacity_report.py`.
- المدخلات والمخرجات: خيارات `--since`, `--until`, `--search`, `--show-container-id`, `--profile`, `--gpu-log`, `--sglang-log`, `--coldstart-log`, `--ours`؛ مواضع I/O: `row = json.loads(rest[start:])`؛ `row = json.loads(line[start:])`؛ `return path.read_text(encoding="utf-8", errors="replace").splitlines() if path else []`؛ `parser = argparse.ArgumentParser(prog="capacity_report.py", description=__doc__.splitlines()[0])`؛ `parser.add_argument("--since", help="ISO time; with --until, fetch from Modal")`؛ `parser.add_argument("--until")`؛ توجد مواضع إضافية بالمصدر.
- env: `MODAL_PROFILE`.
- الواجهة العامة: `tools/dev/capacity_report.py:51` `percentile`، `tools/dev/capacity_report.py:59` `GpuRecord`، `tools/dev/capacity_report.py:81` `parse_gpu_lines`، `tools/dev/capacity_report.py:105` `concurrency_report`، `tools/dev/capacity_report.py:133` `route_report`، `tools/dev/capacity_report.py:142` `lane_report`، `tools/dev/capacity_report.py:162` `sglang_report`، `tools/dev/capacity_report.py:188` `coldstart_timeline`، `tools/dev/capacity_report.py:204` `our_stage_report`، `tools/dev/capacity_report.py:237` `fetch_modal_lines`، `tools/dev/capacity_report.py:249` `build_report`، `tools/dev/capacity_report.py:267` `main`.
- المراجع بالاسم / القرّاء: `architecture/CATALOG-test.md:674`، `architecture/CATALOG-test.md:676`، `architecture/CATALOG-test.md:5289`، `architecture/CATALOG-test.md:5315`، `architecture/CATALOG-test.md:5316`، `architecture/CATALOG-test.md:5318`، `architecture/CATALOG-test.md:5320`، `architecture/CATALOG-test.md:5321`.

### `tools/dev/check_mobile_bearer.py`

- الغرض: فحص التحقق من mobile bearer؛ ملف `Python`؛ الغرض حسب وصف المصدر: Run OUR mobile bearer check against the real university site, printing no secret.
- الأمر: `python tools/dev/check_mobile_bearer.py`.
- المدخلات والمخرجات: خيارات `--site`, `--token-file`؛ مواضع I/O: `token = str(json.loads(path.read_text(encoding="utf-8")).get("access_token") or "").strip()`؛ `parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])`؛ `parser.add_argument("--site", required=True, help="e.g. https://motc.albasarcamp.org")`؛ `parser.add_argument("--token-file", type=Path, default=DEFAULT_TOKEN_FILE, help="the JSON get_mobile_test_token.py saved")`.
- env: لا أسماء ظاهرة في وصول `os.getenv` / `os.environ` المباشر؛ قد تمر إعدادات عبر وحدات أخرى..
- الواجهة العامة: `tools/dev/check_mobile_bearer.py:72` `read_token`، `tools/dev/check_mobile_bearer.py:82` `site_origin`، `tools/dev/check_mobile_bearer.py:89` `build_client`، `tools/dev/check_mobile_bearer.py:93` `check_token`، `tools/dev/check_mobile_bearer.py:114` `check_cache`، `tools/dev/check_mobile_bearer.py:122` `check_random_token`، `tools/dev/check_mobile_bearer.py:143` `check_bootstrap`، `tools/dev/check_mobile_bearer.py:163` `main`.
- المراجع بالاسم / القرّاء: `scr/integrations/frappe_rest/client.py:231`، `architecture/MODULAR-MONOLITH-PLAN.md:3781`، `architecture/MODULAR-MONOLITH-PLAN.md:3782`، `architecture/MODULAR-MONOLITH-PLAN.md:3783`، `architecture/MODULAR-MONOLITH-PLAN.md:3784`، `architecture/CATALOG-test.md:5289`، `architecture/CATALOG-test.md:5322`، `architecture/CATALOG-test.md:5323`، `architecture/CATALOG-test.md:5324`، `architecture/CATALOG-test.md:5326`، `architecture/CATALOG-test.md:5327`، `architecture/CATALOG-test.md:5329`؛ نتائج إضافية موجودة.

### `tools/dev/eval_questions.json`

- النوع والحجم: `.json`؛ 6318 bytes. مؤشر المحتوى: `"version": 1,`. يُستخدم كمدخل بيانات؛ لا يُشغّل مباشرة.
- المراجع بالاسم / القرّاء: `tools/dev/turn_analysis_cases.json:3`، `tools/dev/answer_replay.py:12`، `tools/dev/answer_replay.py:58`، `tools/dev/harness_eval/tests/test_corpus_and_score.py:83`، `tools/dev/harness_eval/build_cases_v2.py:15`، `tools/dev/harness_eval/build_cases_v2.py:217`، `tools/dev/assistant_eval.py:3`، `tools/dev/assistant_eval.py:276`، `tools/dev/answer_replay_cases.json:2`، `test/tools/dev/test_assistant_eval.py:12`، `test/tools/dev/test_turn_analysis_cases.py:11`.

### `tools/dev/eval_sudan_students.json`

- النوع والحجم: `.json`؛ 110567 bytes. لم تُقرأ محتوياته كاملة لأن حجمه يتجاوز 100KB. يُستخدم كمدخل بيانات؛ لا يُشغّل مباشرة.
- المراجع بالاسم / القرّاء: `tools/dev/harness_eval/build_cases.py:6`، `tools/dev/harness_eval/build_cases.py:22`، `tools/dev/harness_eval/build_cases_v2.py:167`، `tools/dev/harness_eval/build_cases_v2.py:979`.

### `tools/dev/fetch_raven_source.sh`

- الغرض: جلب مصدر Raven عند النسخة المثبتة؛ ملف `shell`؛ الغرض حسب وصف المصدر: Reproduce `.cache/raven-source` at the reviewed Raven pin from GitHub.
- الأمر: `bash tools/dev/fetch_raven_source.sh`.
- المدخلات والمخرجات: عبر معاملات الواجهة وقيم الإرجاع؛ لا يظهر I/O مباشر بالنمط المفحوص.
- env: `RAVEN_SOURCE_UPSTREAM`.
- الواجهة العامة: لا تعريفات Python؛ نقطة التشغيل هي الملف نفسه.
- المراجع بالاسم / القرّاء: `tools/dev/build_raven_offline_wheels.sh:13`، `test/tools/test_raven_source_tooling.py:5`، `test/tools/test_raven_source_tooling.py:25`، `test/tools/test_raven_source_tooling.py:74`، `test/tools/test_raven_source_tooling.py:85`، `.gitignore:205`، `infrastructure/raven_isolated/bootstrap.sh:79`، `infrastructure/raven_isolated/compose.yml:66`.

### `tools/dev/get_mobile_test_token.py`

- الغرض: الحصول على token اختبار باستخدام OAuth وPKCE؛ ملف `Python`؛ الغرض حسب وصف المصدر: Get a real mobile access token on staging the way the app does (OAuth code + PKCE).
- الأمر: `python tools/dev/get_mobile_test_token.py`.
- المدخلات والمخرجات: خيارات `--site`, `--out`, `--refresh`؛ مواضع I/O: `descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)`؛ `json.dump(value, handle)`؛ `raw = json.loads(path.read_text(encoding="utf-8"))`؛ `parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])`؛ `parser.add_argument("--site", required=True, help="e.g. https://motc-staging.albasarcamp.org")`؛ `parser.add_argument("--out", type=Path, default=DEFAULT_OUT, help="where the token response is saved (0600)")`؛ توجد مواضع إضافية بالمصدر.
- env: لا أسماء ظاهرة في وصول `os.getenv` / `os.environ` المباشر؛ قد تمر إعدادات عبر وحدات أخرى..
- الواجهة العامة: `tools/dev/get_mobile_test_token.py:47` `pkce_pair`، `tools/dev/get_mobile_test_token.py:55` `authorize_url`، `tools/dev/get_mobile_test_token.py:68` `code_from_callback`، `tools/dev/get_mobile_test_token.py:85` `callback_state`، `tools/dev/get_mobile_test_token.py:99` `load_pending`، `tools/dev/get_mobile_test_token.py:122` `main`.
- المراجع بالاسم / القرّاء: `tools/dev/probe_frappe_access.py:90`، `tools/dev/staging_mobile_auth_check.py:53`، `tools/dev/staging_mobile_auth_check.py:227`، `tools/dev/mobile_doctor.py:35`، `tools/dev/check_mobile_bearer.py:76`، `tools/dev/check_mobile_bearer.py:166`، `test/tools/dev/test_mobile_doctor.py:28`، `architecture/CATALOG-test.md:5289`، `architecture/CATALOG-test.md:5331`، `architecture/CATALOG-test.md:5332`، `architecture/CATALOG-test.md:5333`، `architecture/CATALOG-test.md:5335`؛ نتائج إضافية موجودة.

### `tools/dev/gpu_experiment.py`

- الغرض: إدارة تجربة سعة GPU منفصلة؛ ملف `Python`؛ الغرض حسب وصف المصدر: Deploy, locate and stop the GPU capacity-experiment app (plan 2026-11-24, Part 6).
- الأمر: `python tools/dev/gpu_experiment.py`.
- المدخلات والمخرجات: خيارات `--name`, `--yes`, `--profile`, `--set`؛ مواضع I/O: `parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)`؛ `sub.add_argument("--profile", required=True)`؛ `sub.add_argument("--set", action="append", default=[], metavar="FIELD=VALUE")`؛ `sub.add_argument("--yes", action="store_true")`؛ `stop.add_argument("--yes", action="store_true")`.
- env: لا أسماء ظاهرة في وصول `os.getenv` / `os.environ` المباشر؛ قد تمر إعدادات عبر وحدات أخرى..
- الواجهة العامة: `tools/dev/gpu_experiment.py:45` `ExperimentError`، `tools/dev/gpu_experiment.py:49` `parse_overrides`، `tools/dev/gpu_experiment.py:66` `experiment_environment`، `tools/dev/gpu_experiment.py:79` `deploy_command`، `tools/dev/gpu_experiment.py:83` `stop_command`، `tools/dev/gpu_experiment.py:98` `main`.
- المراجع بالاسم / القرّاء: `architecture/MODULAR-MONOLITH-PLAN.md:3785`، `architecture/MODULAR-MONOLITH-PLAN.md:3786`، `architecture/CATALOG-test.md:5193`، `architecture/CATALOG-test.md:5289`، `architecture/CATALOG-test.md:5340`، `architecture/CATALOG-test.md:5341`، `architecture/CATALOG-test.md:5342`، `architecture/CATALOG-test.md:5343`، `architecture/CATALOG-test.md:5345`، `architecture/CATALOG-test.md:5346`، `architecture/CATALOG-test.md:5347`، `architecture/CATALOG-test.md:5349`؛ نتائج إضافية موجودة.

### `tools/dev/harness_eval/build_assets.py`

- الغرض: إنشاء أصول corpus المحلي؛ ملف `Python`؛ الغرض حسب وصف المصدر: Build the local assets of the Harness² corpus v2 under ``.cache/harness/`` (never git).
- الأمر: `python tools/dev/harness_eval/build_assets.py`.
- المدخلات والمخرجات: مواضع I/O: `pages = [Image.open(p).convert("RGB") for p in sorted(Path(work).glob("page*.png"))]`؛ `pixels = np.asarray(Image.open(source).convert("L"), dtype=np.uint8)`؛ `return hashlib.sha256(path.read_bytes()).hexdigest()`؛ `glossary.write_text(pdf_text(SOURCES / "nei-diabetes-glossary.pdf"), encoding="utf-8")`؛ `ar_txt.write_text(AR_GLAUCOMA, encoding="utf-8")`؛ `(OUT / "assets.json").write_text(json.dumps(assets, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")`.
- env: لا أسماء ظاهرة في وصول `os.getenv` / `os.environ` المباشر؛ قد تمر إعدادات عبر وحدات أخرى..
- الواجهة العامة: `tools/dev/harness_eval/build_assets.py:52` `pdf_text`، `tools/dev/harness_eval/build_assets.py:56` `paragraphs`، `tools/dev/harness_eval/build_assets.py:60` `write_docx`، `tools/dev/harness_eval/build_assets.py:69` `write_pptx`، `tools/dev/harness_eval/build_assets.py:81` `write_scanned_pdf`، `tools/dev/harness_eval/build_assets.py:91` `write_dicom`، `tools/dev/harness_eval/build_assets.py:125` `sha`، `tools/dev/harness_eval/build_assets.py:129` `build`.
- المراجع بالاسم / القرّاء: `architecture/CATALOG-test.md:798`، `architecture/CATALOG-test.md:799`، `architecture/CATALOG-test.md:801`، `architecture/CATALOG-test.md:802`، `architecture/CATALOG-test.md:804`، `architecture/CATALOG-test.md:805`، `architecture/CATALOG-test.md:807`، `architecture/CATALOG-test.md:808`، `architecture/CATALOG-test.md:810`، `architecture/CATALOG-test.md:811`، `architecture/CATALOG-test.md:813`، `architecture/CATALOG-test.md:814`؛ نتائج إضافية موجودة.

### `tools/dev/harness_eval/build_cases.py`

- الغرض: إنشاء حالات corpus الأولى؛ ملف `Python`؛ الغرض حسب وصف المصدر: Build ``cases.json``: the labelled cases of the Harness² round (2026-11-09).
- الأمر: `python tools/dev/harness_eval/build_cases.py`.
- المدخلات والمخرجات: مواضع I/O: `SUDAN = json.loads((ROOT / "tools/dev/eval_sudan_students.json").read_text(encoding="utf-8"))`؛ `OUT.write_text(json.dumps(cases, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")`.
- env: لا أسماء ظاهرة في وصول `os.getenv` / `os.environ` المباشر؛ قد تمر إعدادات عبر وحدات أخرى..
- الواجهة العامة: `tools/dev/harness_eval/build_cases.py:48` `sudan_case`، `tools/dev/harness_eval/build_cases.py:132` `build`.
- المراجع بالاسم / القرّاء: `architecture/CATALOG-test.md:813`، `architecture/CATALOG-test.md:814`، `architecture/CATALOG-test.md:883`، `architecture/CATALOG-test.md:884`.

### `tools/dev/harness_eval/build_cases_v2.py`

- الغرض: إنشاء corpus v2 والتحقق منه؛ ملف `Python`؛ الغرض حسب وصف المصدر: Build the Harness² corpus v2 (plan, top section of iridescent-jumping-gem.md, phase 2.1-2.2).
- الأمر: `python tools/dev/harness_eval/build_cases_v2.py`.
- المدخلات والمخرجات: خيارات `--check`؛ مواضع I/O: `sudan = {x["id"]: x for x in json.loads((ROOT / "tools/dev/eval_sudan_students.json").read_text(encoding="utf-8"))}`؛ `for item in json.loads((HERE / "cases.json").read_text(encoding="utf-8")):`؛ `data = json.loads((ROOT / "tools/dev/eval_questions.json").read_text(encoding="utf-8"))`؛ `data = json.loads((ROOT / "tools/dev/turn_analysis_cases.json").read_text(encoding="utf-8"))`؛ `data = json.loads((ROOT / "tools/dev/answer_replay_cases.json").read_text(encoding="utf-8"))`؛ `rows = json.loads((ROOT / "design/review/eval/ATTACHMENT-CLASSIFIER-CASES-20261110.json").read_text(encoding="utf-8"))`؛ توجد مواضع إضافية بالمصدر.
- env: لا أسماء ظاهرة في وصول `os.getenv` / `os.environ` المباشر؛ قد تمر إعدادات عبر وحدات أخرى..
- الواجهة العامة: `tools/dev/harness_eval/build_cases_v2.py:97` `norm_text`، `tools/dev/harness_eval/build_cases_v2.py:106` `detect_lang`، `tools/dev/harness_eval/build_cases_v2.py:114` `reply_lang`، `tools/dev/harness_eval/build_cases_v2.py:121` `stable_hash`، `tools/dev/harness_eval/build_cases_v2.py:125` `make`، `tools/dev/harness_eval/build_cases_v2.py:166` `load_round1`، `tools/dev/harness_eval/build_cases_v2.py:216` `load_eval_questions`، `tools/dev/harness_eval/build_cases_v2.py:242` `load_turn_analysis`، `tools/dev/harness_eval/build_cases_v2.py:262` `load_answer_replay`، `tools/dev/harness_eval/build_cases_v2.py:275` `load_attachment`، `tools/dev/harness_eval/build_cases_v2.py:288` `load_who_probe`، `tools/dev/harness_eval/build_cases_v2.py:317` `load_ophthalmology`، `tools/dev/harness_eval/build_cases_v2.py:346` `load_answer_eval`، `tools/dev/harness_eval/build_cases_v2.py:576` `new_cases`، `tools/dev/harness_eval/build_cases_v2.py:676` `first_sentence`، `tools/dev/harness_eval/build_cases_v2.py:699` `lms_cases`، `tools/dev/harness_eval/build_cases_v2.py:754` `add_patterns`، `tools/dev/harness_eval/build_cases_v2.py:781` `dedupe_key`، `tools/dev/harness_eval/build_cases_v2.py:787` `merge`، `tools/dev/harness_eval/build_cases_v2.py:811` `mark_real`، `tools/dev/harness_eval/build_cases_v2.py:819` `assign_splits`، `tools/dev/harness_eval/build_cases_v2.py:862` `validate`، `tools/dev/harness_eval/build_cases_v2.py:881` `counts`، `tools/dev/harness_eval/build_cases_v2.py:905` `attach_gold_refs`، `tools/dev/harness_eval/build_cases_v2.py:939` `apply_rebind`، `tools/dev/harness_eval/build_cases_v2.py:978` `build`، `tools/dev/harness_eval/build_cases_v2.py:997` `serialise`، `tools/dev/harness_eval/build_cases_v2.py:1001` `main`.
- المراجع بالاسم / القرّاء: `architecture/CATALOG-tools-infra.md:531`، `architecture/CATALOG-test.md:813`، `architecture/CATALOG-test.md:814`، `architecture/CATALOG-test.md:828`، `architecture/CATALOG-test.md:829`، `architecture/CATALOG-test.md:837`، `architecture/CATALOG-test.md:838`، `architecture/CATALOG-test.md:855`، `architecture/CATALOG-test.md:856`، `architecture/CATALOG-test.md:883`، `architecture/CATALOG-test.md:884`، `architecture/CATALOG-tools-load.md:271`.

### `tools/dev/harness_eval/cases.json`

- النوع والحجم: `.json`؛ 100572 bytes. لم تُقرأ محتوياته كاملة لأن حجمه يتجاوز 100KB. يُستخدم كمدخل بيانات؛ لا يُشغّل مباشرة.
- المراجع بالاسم / القرّاء: `tools/dev/answer_replay.py:8`، `tools/dev/answer_replay.py:56`، `tools/dev/harness_eval/cases_v2.counts.json:127`، `tools/dev/harness_eval/score_v1.py:93`، `tools/dev/harness_eval/build_cases.py:1`، `tools/dev/harness_eval/build_cases.py:14`، `tools/dev/harness_eval/build_cases.py:24`، `tools/dev/harness_eval/runner_v1.py:137`، `tools/dev/harness_eval/cases_v2.json:36`، `tools/dev/harness_eval/cases_v2.json:80`، `tools/dev/harness_eval/cases_v2.json:121`، `tools/dev/harness_eval/cases_v2.json:162`؛ نتائج إضافية موجودة.

### `tools/dev/harness_eval/cases_v2.counts.json`

- النوع والحجم: `.json`؛ 2202 bytes. مؤشر المحتوى: `"total": 767,`. يُستخدم كمدخل بيانات؛ لا يُشغّل مباشرة.
- المراجع بالاسم / القرّاء: `tools/dev/harness_eval/build_cases_v2.py:11`، `tools/dev/harness_eval/build_cases_v2.py:49`، `architecture/CATALOG-test.md:828`، `architecture/CATALOG-test.md:829`، `architecture/CATALOG-test.md:837`، `architecture/CATALOG-test.md:838`، `architecture/CATALOG-test.md:855`، `architecture/CATALOG-test.md:856`، `architecture/CATALOG-test.md:883`، `architecture/CATALOG-test.md:884`.

### `tools/dev/harness_eval/cases_v2.json`

- النوع والحجم: `.json`؛ 745779 bytes. لم تُقرأ محتوياته كاملة لأن حجمه يتجاوز 100KB. يُستخدم كمدخل بيانات؛ لا يُشغّل مباشرة.
- المراجع بالاسم / القرّاء: `tools/dev/harness_eval/run.py:7`، `tools/dev/harness_eval/run.py:41`، `tools/dev/harness_eval/build_cases_v2.py:8`، `tools/dev/harness_eval/build_cases_v2.py:47`، `architecture/CATALOG-test.md:813`، `architecture/CATALOG-test.md:814`، `architecture/CATALOG-test.md:828`، `architecture/CATALOG-test.md:829`، `architecture/CATALOG-test.md:837`، `architecture/CATALOG-test.md:838`، `architecture/CATALOG-test.md:855`، `architecture/CATALOG-test.md:856`؛ نتائج إضافية موجودة.

### `tools/dev/harness_eval/content_rebind.json`

- النوع والحجم: `.json`؛ 7396 bytes. مؤشر المحتوى: `"about": "Cases whose gold text left the library (plan 2026-11-19 evening, phase 1.5). Geometrical Optics: the Wikipedia articles were replaced by the college's`. يُستخدم كمدخل بيانات؛ لا يُشغّل مباشرة.
- المراجع بالاسم / القرّاء: `tools/dev/harness_eval/build_cases_v2.py:936`، `tools/dev/harness_eval/build_cases_v2.py:940`.

### `tools/dev/harness_eval/oracle_compare.py`

- الغرض: مقارنة نتائج الاسترجاع بين تشغيلين؛ ملف `Python`؛ الغرض حسب وصف المصدر: Compare the retrieval of two harness runs case by case (plan 2026-11-11, wave 0.2).
- الأمر: `python tools/dev/harness_eval/oracle_compare.py`.
- المدخلات والمخرجات: خيارات `--floor`؛ مواضع I/O: `for line in path.read_text(encoding="utf-8").splitlines():`؛ `row = json.loads(line)`؛ `parser = argparse.ArgumentParser(prog="oracle_compare.py", description=__doc__.splitlines()[0])`؛ `parser.add_argument("before", type=Path)`؛ `parser.add_argument("after", type=Path)`؛ `parser.add_argument("--floor", type=float, default=DEFAULT_FLOOR)`؛ توجد مواضع إضافية بالمصدر.
- env: لا أسماء ظاهرة في وصول `os.getenv` / `os.environ` المباشر؛ قد تمر إعدادات عبر وحدات أخرى..
- الواجهة العامة: `tools/dev/harness_eval/oracle_compare.py:29` `load_run`، `tools/dev/harness_eval/oracle_compare.py:47` `compare_runs`، `tools/dev/harness_eval/oracle_compare.py:84` `gate`، `tools/dev/harness_eval/oracle_compare.py:98` `main`.
- المراجع بالاسم / القرّاء: `architecture/MODULAR-MONOLITH-PLAN.md:3832`.

### `tools/dev/harness_eval/run.py`

- الغرض: تشغيل variant من harness v2؛ ملف `Python`؛ الغرض حسب وصف المصدر: Run one Harness² v2 variant on the production answer path (inside the dispatcher container).
- الأمر: `python tools/dev/harness_eval/run.py`.
- المدخلات والمخرجات: خيارات `--overlay-src`, `--release`, `--delete`, `--exclude`, `--short`, `--variant`, `--split`, `--allow-heldout`, `--kinds`, `--ids`, `--repeat`, `--concurrency`, `--retrieval-only`, `--abort-window`, `--abort-rate`, `--requeue-retries`, `--tag`, `--extra-cases`, `--dry-run`؛ مواضع I/O: `source = (HERE / "runner.py").read_text(encoding="utf-8")`؛ `return (head + "import json as _json\nBUNDLE = _json.loads(" + repr(json.dumps(bundle, ensure_ascii=False)) + ")\n"`؛ `cases = json.loads(CASES.read_text(encoding="utf-8"))["cases"]`؛ `cases += json.loads(PRIVATE.read_text(encoding="utf-8"))["cases"]`؛ `cases += json.loads(extra.read_text(encoding="utf-8"))["cases"]`؛ `return "\n".join(p.read_text(encoding="utf-8", errors="ignore") for p in (ROOT / "scr").rglob("*.py"))`؛ توجد مواضع إضافية بالمصدر.
- env: لا أسماء ظاهرة في وصول `os.getenv` / `os.environ` المباشر؛ قد تمر إعدادات عبر وحدات أخرى..
- الواجهة العامة: `tools/dev/harness_eval/run.py:55` `remote_script`، `tools/dev/harness_eval/run.py:71` `remote_command`، `tools/dev/harness_eval/run.py:83` `push_overlay`، `tools/dev/harness_eval/run.py:93` `load_cases`، `tools/dev/harness_eval/run.py:104` `select`، `tools/dev/harness_eval/run.py:115` `settings_names_in_code`، `tools/dev/harness_eval/run.py:119` `check_variant`، `tools/dev/harness_eval/run.py:141` `harness_commit`، `tools/dev/harness_eval/run.py:147` `build_bundle`، `tools/dev/harness_eval/run.py:161` `plan`، `tools/dev/harness_eval/run.py:173` `main`.
- المراجع بالاسم / القرّاء: `tools/dev/harness_eval/runner.py:3`، `tools/dev/harness_eval/runner.py:28`، `tools/dev/harness_eval/runner.py:74`، `tools/dev/harness_eval/build_cases_v2.py:13`، `tools/dev/harness_eval/run_v1.py:3`، `test/inventory/non_rag_coverage_report-20261006.json:22526`، `test/inventory/non_rag_coverage_report.json:18405`.

### `tools/dev/harness_eval/run_v1.py`

- الغرض: تشغيل variant من harness الأول؛ ملف `Python`؛ الغرض حسب وصف المصدر: Run one harness variant of ``variants.json`` on production (inside the dispatcher container).
- الأمر: `python tools/dev/harness_eval/run_v1.py`.
- المدخلات والمخرجات: خيارات `--variant`, `--groups`, `--ids`, `--concurrency`, `--tag`؛ مواضع I/O: `parser = argparse.ArgumentParser()`؛ `parser.add_argument("--variant", required=True)`؛ `parser.add_argument("--groups", default="")`؛ `parser.add_argument("--ids", default="")`؛ `parser.add_argument("--concurrency", type=int, default=3)`؛ `parser.add_argument("--tag", default="")`؛ توجد مواضع إضافية بالمصدر.
- env: لا أسماء ظاهرة في وصول `os.getenv` / `os.environ` المباشر؛ قد تمر إعدادات عبر وحدات أخرى..
- الواجهة العامة: `tools/dev/harness_eval/run_v1.py:26` `main`.
- المراجع بالاسم / القرّاء: `architecture/CATALOG-test.md:883`، `architecture/CATALOG-test.md:884`.

### `tools/dev/harness_eval/runner.py`

- الغرض: تنفيذ حالات corpus v2 على مسار الإجابة؛ ملف `Python`؛ الغرض حسب وصف المصدر: Harness² runner v2: the production answer path over the corpus v2 (plan 2.3, H1/H5/H6).
- الأمر: `لا تشغيل مستقل ظاهر؛ يُستورد كـ module أو يُستخدم عبر المستدعي.`.
- المدخلات والمخرجات: مواضع I/O: `parsed = json.loads(call["text"])`؛ `print(json.dumps(row, ensure_ascii=False, default=str), flush=True)`.
- env: لا أسماء ظاهرة في وصول `os.getenv` / `os.environ` المباشر؛ قد تمر إعدادات عبر وحدات أخرى..
- الواجهة العامة: `tools/dev/harness_eval/runner.py:73` `apply_env_overrides`، `tools/dev/harness_eval/runner.py:86` `apply_prompt_overrides`، `tools/dev/harness_eval/runner.py:105` `is_provider_error`، `tools/dev/harness_eval/runner.py:117` `AbortTracker`، `tools/dev/harness_eval/runner.py:137` `case_channel`، `tools/dev/harness_eval/runner.py:142` `build_sources`، `tools/dev/harness_eval/runner.py:168` `image_references`، `tools/dev/harness_eval/runner.py:182` `MaterialNotReady`، `tools/dev/harness_eval/runner.py:186` `selection_for`، `tools/dev/harness_eval/runner.py:220` `synthetic_job`، `tools/dev/harness_eval/runner.py:439` `norm`، `tools/dev/harness_eval/runner.py:458` `CaseImageRefused`، `tools/dev/harness_eval/runner.py:462` `retrieval_facts`، `tools/dev/harness_eval/runner.py:507` `turn_facts`، `tools/dev/harness_eval/runner.py:528` `plain`، `tools/dev/harness_eval/runner.py:540` `outcome_row`، `tools/dev/harness_eval/runner.py:582` `EvaluationRuntime`، `tools/dev/harness_eval/runner.py:740` `run_all`، `tools/dev/harness_eval/runner.py:764` `runtime_from_environment`، `tools/dev/harness_eval/runner.py:844` `main`.
- المراجع بالاسم / القرّاء: `tools/dev/answer_replay.py:19`، `tools/dev/answer_replay.py:59`، `tools/dev/model_ready.py:10`، `tools/dev/harness_eval/run.py:10`، `tools/dev/harness_eval/run.py:56`، `tools/dev/harness_eval/run.py:58`، `tools/dev/harness_eval/run.py:143`، `tools/dev/harness_eval/run_v1.py:5`، `tools/dev/harness_eval/run_v1.py:49`، `test/tools/cluster/test_orchestration.py:155`، `test/boundaries/import_baseline.json:191`، `test/boundaries/import_baseline.json:192`؛ نتائج إضافية موجودة.

### `tools/dev/harness_eval/runner_v1.py`

- الغرض: تنفيذ حالات harness الأول على مسار الإجابة؛ ملف `Python`؛ الغرض حسب وصف المصدر: Harness² probe runner: one production harness variant over the labelled cases (run in the dispatcher).
- الأمر: `لا تشغيل مستقل ظاهر؛ يُستورد كـ module أو يُستخدم عبر المستدعي.`.
- المدخلات والمخرجات: مواضع I/O: `print(json.dumps({"event": "ready", "ready": ready, "variant": V["name"],`؛ `print(json.dumps(await task, ensure_ascii=False), flush=True)`.
- env: لا أسماء ظاهرة في وصول `os.getenv` / `os.environ` المباشر؛ قد تمر إعدادات عبر وحدات أخرى..
- الواجهة العامة: `tools/dev/harness_eval/runner_v1.py:78` `EvaluationActorResolver`، `tools/dev/harness_eval/runner_v1.py:92` `find_policy_holder`، `tools/dev/harness_eval/runner_v1.py:209` `apply_a2`، `tools/dev/harness_eval/runner_v1.py:221` `course_chapters`، `tools/dev/harness_eval/runner_v1.py:228` `selection_for`، `tools/dev/harness_eval/runner_v1.py:243` `norm`، `tools/dev/harness_eval/runner_v1.py:247` `wait_ready`، `tools/dev/harness_eval/runner_v1.py:256` `wire`، `tools/dev/harness_eval/runner_v1.py:265` `generate`، `tools/dev/harness_eval/runner_v1.py:290` `move_language_rule`، `tools/dev/harness_eval/runner_v1.py:308` `add_attachment_fact`، `tools/dev/harness_eval/runner_v1.py:320` `add_intent_to_header`، `tools/dev/harness_eval/runner_v1.py:335` `add_intent`، `tools/dev/harness_eval/runner_v1.py:345` `msgs`، `tools/dev/harness_eval/runner_v1.py:369` `answer_facts`، `tools/dev/harness_eval/runner_v1.py:377` `retrieve`، `tools/dev/harness_eval/runner_v1.py:394` `retrieval_facts`، `tools/dev/harness_eval/runner_v1.py:421` `image_uri`، `tools/dev/harness_eval/runner_v1.py:429` `one`، `tools/dev/harness_eval/runner_v1.py:582` `main`.
- المراجع بالاسم / القرّاء: `test/boundaries/import_baseline.json:224`، `architecture/MODULAR-MONOLITH-PLAN.md:2217`، `architecture/MODULAR-MONOLITH-PLAN.md:3808`، `architecture/MODULAR-MONOLITH-PLAN.md:3809`، `architecture/MODULAR-MONOLITH-PLAN.md:3810`، `architecture/MODULAR-MONOLITH-PLAN.md:3811`، `architecture/MODULAR-MONOLITH-PLAN.md:3812`، `architecture/MODULAR-MONOLITH-PLAN.md:3813`، `architecture/MODULAR-MONOLITH-PLAN.md:3814`، `architecture/MODULAR-MONOLITH-PLAN.md:3815`، `architecture/MODULAR-MONOLITH-PLAN.md:3816`، `architecture/MODULAR-MONOLITH-PLAN.md:3817`؛ نتائج إضافية موجودة.

### `tools/dev/harness_eval/score.py`

- الغرض: حساب نتائج تشغيلات harness v2؛ ملف `Python`؛ الغرض حسب وصف المصدر: Score Harness² v2 runs per split (plan 2.3, H3/H4/H6).
- الأمر: `python tools/dev/harness_eval/score.py`.
- المدخلات والمخرجات: خيارات `--split`, `--by`, `--sample`, `--kind`؛ مواضع I/O: `for line in run_path(name).read_text(encoding="utf-8").splitlines():`؛ `row = json.loads(line)`؛ `return len({json.dumps(v, ensure_ascii=False, sort_keys=True) for v in values}) == 1`؛ `rubric = json.loads(RUBRIC.read_text(encoding="utf-8")).get("dimensions", {}) if RUBRIC.exists() else {}`؛ `with out.open("w", encoding="utf-8") as sink:`؛ `sink.write(json.dumps({`؛ توجد مواضع إضافية بالمصدر.
- env: لا أسماء ظاهرة في وصول `os.getenv` / `os.environ` المباشر؛ قد تمر إعدادات عبر وحدات أخرى..
- الواجهة العامة: `tools/dev/harness_eval/score.py:82` `run_path`، `tools/dev/harness_eval/score.py:90` `load_run`، `tools/dev/harness_eval/score.py:100` `load_cases`، `tools/dev/harness_eval/score.py:112` `words`، `tools/dev/harness_eval/score.py:116` `answer_language`، `tools/dev/harness_eval/score.py:123` `stops_after_lead_in`، `tools/dev/harness_eval/score.py:131` `echoes`، `tools/dev/harness_eval/score.py:142` `unsent_image_reply`، `tools/dev/harness_eval/score.py:155` `gold_file_kept`، `tools/dev/harness_eval/score.py:169` `citation_facts`، `tools/dev/harness_eval/score.py:180` `part_coverage`، `tools/dev/harness_eval/score.py:199` `pct`، `tools/dev/harness_eval/score.py:203` `quantile`، `tools/dev/harness_eval/score.py:208` `measures`، `tools/dev/harness_eval/score.py:306` `stability`، `tools/dev/harness_eval/score.py:328` `group_value`، `tools/dev/harness_eval/score.py:336` `table`، `tools/dev/harness_eval/score.py:371` `judge_input`، `tools/dev/harness_eval/score.py:404` `judge_score`، `tools/dev/harness_eval/score.py:427` `main`.
- المراجع بالاسم / القرّاء: `tools/dev/harness_eval/score_v1.py:3`، `architecture/MODULAR-MONOLITH-PLAN.md:3831`، `architecture/CATALOG-test.md:864`، `architecture/CATALOG-test.md:865`، `architecture/CATALOG-tools-load.md:271`.

### `tools/dev/harness_eval/score_v1.py`

- الغرض: حساب نتائج تشغيلات harness الأول؛ ملف `Python`؛ الغرض حسب وصف المصدر: Score harness-variant runs against the requirements (Harness² round 1, 2026-11-09).
- الأمر: `python tools/dev/harness_eval/score_v1.py`.
- المدخلات والمخرجات: مواضع I/O: `for line in (RUNS / f"{name}.jsonl").read_text(encoding="utf-8").splitlines():`؛ `row = json.loads(line)`؛ `cases = {c["id"]: c for c in json.loads((Path(__file__).with_name("cases.json")).read_text(encoding="utf-8"))}`.
- env: لا أسماء ظاهرة في وصول `os.getenv` / `os.environ` المباشر؛ قد تمر إعدادات عبر وحدات أخرى..
- الواجهة العامة: `tools/dev/harness_eval/score_v1.py:28` `load`، `tools/dev/harness_eval/score_v1.py:38` `pct`، `tools/dev/harness_eval/score_v1.py:42` `p`، `tools/dev/harness_eval/score_v1.py:47` `measures`، `tools/dev/harness_eval/score_v1.py:92` `main`.
- المراجع بالاسم / القرّاء: `architecture/CATALOG-test.md:883`، `architecture/CATALOG-test.md:884`.

### `tools/dev/harness_eval/stage_files.py`

- الغرض: رفع ملفات حالات الطالب لتهيئة الاختبار؛ ملف `Python`؛ الغرض حسب وصف المصدر: Stage the corpus's student files for the test student (plan 2026-11-10, phase 2/5).
- الأمر: `python tools/dev/harness_eval/stage_files.py`.
- المدخلات والمخرجات: خيارات `--credentials`, `--course`؛ مواضع I/O: `parser = argparse.ArgumentParser(prog="stage_files.py", description=__doc__.splitlines()[0])`؛ `parser.add_argument("--credentials", type=Path, required=True)`؛ `parser.add_argument("--course", default=COURSE)`؛ `staged = json.loads(FILE_MAP.read_text(encoding="utf-8")) if FILE_MAP.exists() else {}`؛ `files=[("file", (path.name, path.read_bytes(), content_type))],`؛ `FILE_MAP.write_text(json.dumps(staged, indent=2, ensure_ascii=False), encoding="utf-8")`.
- env: لا أسماء ظاهرة في وصول `os.getenv` / `os.environ` المباشر؛ قد تمر إعدادات عبر وحدات أخرى..
- الواجهة العامة: `tools/dev/harness_eval/stage_files.py:37` `main`.
- المراجع بالاسم / القرّاء: لم يجد `grep -rn` الاسم الحرفي خارج الملف؛ قد يستعمله مستدعٍ عبر import أو مسار ديناميكي.

### `tools/dev/harness_eval/tests/test_corpus_and_score.py`

- الغرض: اختبار بناء corpus واحتساب النتائج؛ ملف `Python`؛ الغرض حسب وصف المصدر: The corpus v2 builder and the v2 scorer (local only; no model, no database).
- الأمر: `لا تشغيل مستقل ظاهر؛ يُستورد كـ module أو يُستخدم عبر المستدعي.`.
- المدخلات والمخرجات: خيارات `--check`؛ مواضع I/O: `public = json.loads(builder.OUT_PUBLIC.read_text(encoding="utf-8"))["cases"]`؛ `eval_real = json.loads((ROOT / "tools/dev/eval_questions.json").read_text(encoding="utf-8"))`؛ `(tmp_path / "r1.jsonl").write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n", encoding="utf-8")`؛ `rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]`؛ `path.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n", encoding="utf-8")`.
- env: لا أسماء ظاهرة في وصول `os.getenv` / `os.environ` المباشر؛ قد تمر إعدادات عبر وحدات أخرى..
- الواجهة العامة: `tools/dev/harness_eval/tests/test_corpus_and_score.py:20` `load`، `tools/dev/harness_eval/tests/test_corpus_and_score.py:32` `built`، `tools/dev/harness_eval/tests/test_corpus_and_score.py:36` `test_the_files_on_disk_are_what_the_builder_makes`، `tools/dev/harness_eval/tests/test_corpus_and_score.py:40` `test_every_family_has_at_least_25_cases_and_every_dialect_too`، `tools/dev/harness_eval/tests/test_corpus_and_score.py:49` `test_about_30_percent_of_each_kind_is_heldout`، `tools/dev/harness_eval/tests/test_corpus_and_score.py:58` `test_a_question_and_everything_derived_from_it_share_one_split`، `tools/dev/harness_eval/tests/test_corpus_and_score.py:71` `test_source_heldout_splits_are_kept`، `tools/dev/harness_eval/tests/test_corpus_and_score.py:79` `test_no_real_text_reaches_the_public_file`، `tools/dev/harness_eval/tests/test_corpus_and_score.py:93` `test_every_case_has_the_v2_fields_and_valid_values`، `tools/dev/harness_eval/tests/test_corpus_and_score.py:104` `test_every_past_failure_pattern_is_covered`، `tools/dev/harness_eval/tests/test_corpus_and_score.py:110` `test_dedupe_merges_by_normalised_text_and_keeps_every_origin`، `tools/dev/harness_eval/tests/test_corpus_and_score.py:120` `test_answer_measures`، `tools/dev/harness_eval/tests/test_corpus_and_score.py:139` `test_every_gold_case_counts_in_the_recall_and_the_gold_file_is_scored`، `tools/dev/harness_eval/tests/test_corpus_and_score.py:158` `test_the_runner_matches_the_gold_file_by_resource_and_page`، `tools/dev/harness_eval/tests/test_corpus_and_score.py:168` `test_citation_and_part_coverage`، `tools/dev/harness_eval/tests/test_corpus_and_score.py:180` `run_dir`، `tools/dev/harness_eval/tests/test_corpus_and_score.py:208` `test_the_table_is_per_split_with_repeat_stability`، `tools/dev/harness_eval/tests/test_corpus_and_score.py:220` `test_judge_input_and_score_round_trip`.
- المراجع بالاسم / القرّاء: `architecture/CATALOG-tools-load.md:271`.

### `tools/dev/harness_eval/tests/test_oracle_compare.py`

- الغرض: اختبار مقارنة الاسترجاع؛ ملف `Python`؛ الغرض حسب وصف المصدر: The retrieval oracle compares two runs case by case (plan 2026-11-11, wave 0.2).
- الأمر: `لا تشغيل مستقل ظاهر؛ يُستورد كـ module أو يُستخدم عبر المستدعي.`.
- المدخلات والمخرجات: مواضع I/O: `path.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")`.
- env: لا أسماء ظاهرة في وصول `os.getenv` / `os.environ` المباشر؛ قد تمر إعدادات عبر وحدات أخرى..
- الواجهة العامة: `tools/dev/harness_eval/tests/test_oracle_compare.py:23` `test_identical_runs_pass`، `tools/dev/harness_eval/tests/test_oracle_compare.py:31` `test_a_candidate_crossing_the_floor_fails`، `tools/dev/harness_eval/tests/test_oracle_compare.py:39` `test_a_reordered_top_three_fails_even_when_the_set_is_equal`، `tools/dev/harness_eval/tests/test_oracle_compare.py:47` `test_rows_without_oracle_fields_are_ignored`.
- المراجع بالاسم / القرّاء: `architecture/MODULAR-MONOLITH-PLAN.md:3832`.

### `tools/dev/harness_eval/tests/test_runner.py`

- الغرض: اختبار runner بحواف داخل الذاكرة؛ ملف `Python`؛ الغرض حسب وصف المصدر: The v2 runner drives the real ``_generate_answer`` with in-memory edges (no GPU, no database).
- الأمر: `لا تشغيل مستقل ظاهر؛ يُستورد كـ module أو يُستخدم عبر المستدعي.`.
- المدخلات والمخرجات: مواضع I/O: `return ModelAnswer(text=json.dumps(self.turn), finish_reason="stop")`؛ `images = {path: base64.b64encode((ROOT / path).read_bytes()).decode()}`؛ `images = {p: base64.b64encode((ROOT / p).read_bytes()).decode() for c in cases for p in c["images"]}`؛ `variants = {v["name"]: v for v in json.loads((HERE / "variants_v2.json").read_text(encoding="utf-8"))}`.
- env: لا أسماء ظاهرة في وصول `os.getenv` / `os.environ` المباشر؛ قد تمر إعدادات عبر وحدات أخرى..
- الواجهة العامة: `tools/dev/harness_eval/tests/test_runner.py:24` `load`، `tools/dev/harness_eval/tests/test_runner.py:35` `FakeLibrary`، `tools/dev/harness_eval/tests/test_runner.py:77` `FakeModel`، `tools/dev/harness_eval/tests/test_runner.py:104` `ProviderDown`، `tools/dev/harness_eval/tests/test_runner.py:111` `make_runtime`، `tools/dev/harness_eval/tests/test_runner.py:124` `case`، `tools/dev/harness_eval/tests/test_runner.py:143` `test_a_sourced_answer_runs_the_real_handler_and_records_everything`، `tools/dev/harness_eval/tests/test_runner.py:158` `test_history_with_an_earlier_answer_reaches_the_library`، `tools/dev/harness_eval/tests/test_runner.py:169` `test_a_provider_failure_is_an_error_never_an_empty_answer`، `tools/dev/harness_eval/tests/test_runner.py:177` `test_a_degenerate_answer_is_regenerated_on_the_real_path`، `tools/dev/harness_eval/tests/test_runner.py:192` `test_an_image_question_with_no_material_goes_to_the_model_with_its_image`، `tools/dev/harness_eval/tests/test_runner.py:204` `test_unstaged_student_files_are_skipped_not_failed`، `tools/dev/harness_eval/tests/test_runner.py:211` `test_a_sent_file_is_answered_from_exactly_that_file`، `tools/dev/harness_eval/tests/test_runner.py:223` `test_a_retrieval_only_run_calls_no_answer_model`، `tools/dev/harness_eval/tests/test_runner.py:231` `test_the_abort_rule_trips_on_provider_errors_in_the_window`، `tools/dev/harness_eval/tests/test_runner.py:240` `test_run_all_stops_when_the_rule_trips_and_marks_the_run_invalid`، `tools/dev/harness_eval/tests/test_runner.py:249` `test_repeat_runs_every_case_again`، `tools/dev/harness_eval/tests/test_runner.py:257` `test_env_overrides_are_checked_and_applied`، `tools/dev/harness_eval/tests/test_runner.py:268` `test_prompt_overrides_only_touch_prompt_string_constants`، `tools/dev/harness_eval/tests/test_runner.py:283` `test_the_handler_never_opens_a_database_session`، `tools/dev/harness_eval/tests/test_runner.py:289` `test_a_command_is_answered_by_the_fixed_reply_with_no_model_call`، `tools/dev/harness_eval/tests/test_runner.py:297` `test_ok_after_a_cut_answer_takes_the_social_route_without_the_cut_text`، `tools/dev/harness_eval/tests/test_runner.py:310` `test_every_corpus_case_runs_on_the_production_path_with_fakes`، `tools/dev/harness_eval/tests/test_runner.py:329` `test_every_phase_2_variant_reaches_the_retrieval_policy`.
- المراجع بالاسم / القرّاء: `test/boundaries/import_baseline.json:197`، `test/boundaries/import_baseline.json:198`، `test/boundaries/import_baseline.json:199`، `test/boundaries/import_baseline.json:200`، `test/boundaries/import_baseline.json:225`، `test/boundaries/import_baseline.json:226`، `test/boundaries/import_baseline.json:237`، `architecture/MODULAR-MONOLITH-PLAN.md:2198`، `architecture/MODULAR-MONOLITH-PLAN.md:2199`، `architecture/MODULAR-MONOLITH-PLAN.md:2200`، `architecture/MODULAR-MONOLITH-PLAN.md:2201`، `architecture/MODULAR-MONOLITH-PLAN.md:2218`؛ نتائج إضافية موجودة.

### `tools/dev/harness_eval/variants.json`

- النوع والحجم: `.json`؛ 5425 bytes. مؤشر المحتوى: `"name": "v0",`. يُستخدم كمدخل بيانات؛ لا يُشغّل مباشرة.
- المراجع بالاسم / القرّاء: `tools/dev/harness_eval/run_v1.py:1`، `tools/dev/harness_eval/run_v1.py:34`، `architecture/CATALOG-test.md:883`، `architecture/CATALOG-test.md:884`.

### `tools/dev/harness_eval/variants_v2.json`

- النوع والحجم: `.json`؛ 49227 bytes. مؤشر المحتوى: `"name": "v0",`. يُستخدم كمدخل بيانات؛ لا يُشغّل مباشرة.
- المراجع بالاسم / القرّاء: `tools/dev/harness_eval/run.py:8`، `tools/dev/harness_eval/run.py:43`، `tools/dev/harness_eval/tests/test_runner.py:331`.

### `tools/dev/local_backend.py`

- الغرض: إدارة backend محلي دون Raven أو Frappe؛ ملف `Python`؛ الغرض حسب وصف المصدر: Run the whole backend on this machine, with no Raven and no Frappe.
- الأمر: `python tools/dev/local_backend.py`.
- المدخلات والمخرجات: خيارات `--build`, `--wait`, `--provision-qdrant`, `--factory`, `--host`, `--port`, `--resource`, `--lesson`, `--user`, `--volumes`؛ مواضع I/O: `for line in SECRETS_FILE.read_text(encoding="utf-8").splitlines():`؛ `for line in TRACE_FILE.read_text(encoding="utf-8").splitlines():`؛ `fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)`؛ `fd = os.open(SECRETS_FILE, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)`؛ `parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])`؛ `bind.add_argument("--resource", required=True)`؛ توجد مواضع إضافية بالمصدر.
- env: `LOCAL_MOBILE_TOKEN_SITE`, `LOCAL_PROMPT_SYSTEM`.
- الواجهة العامة: `tools/dev/local_backend.py:102` `LocalBackendError`، `tools/dev/local_backend.py:106` `read_secrets`، `tools/dev/local_backend.py:120` `app_environment`، `tools/dev/local_backend.py:171` `trace_environment`، `tools/dev/local_backend.py:218` `cmd_init`، `tools/dev/local_backend.py:242` `cmd_up`، `tools/dev/local_backend.py:246` `cmd_down`، `tools/dev/local_backend.py:250` `cmd_migrate`، `tools/dev/local_backend.py:259` `cmd_seed`، `tools/dev/local_backend.py:263` `cmd_bind_lesson`، `tools/dev/local_backend.py:267` `cmd_api`، `tools/dev/local_backend.py:271` `cmd_dispatcher`، `tools/dev/local_backend.py:275` `cmd_worker`، `tools/dev/local_backend.py:279` `cmd_trace_status`، `tools/dev/local_backend.py:287` `cmd_token`، `tools/dev/local_backend.py:294` `main`.
- المراجع بالاسم / القرّاء: `tools/load/k6/make_tokens.py:36`، `tools/dev/mobile_doctor.py:77`، `tools/dev/mobile_doctor.py:78`، `tools/dev/local_seed.py:3`، `tools/dev/local_seed.py:6`، `test/inventory/non_rag_inventory.json:4403`، `test/inventory/non_rag_inventory.json:13636`، `test/inventory/non_rag_inventory.json:13637`، `test/inventory/non_rag_inventory.json:70043`، `test/inventory/non_rag_inventory.json:70044`، `test/inventory/non_rag_inventory.json:70056`، `test/inventory/non_rag_inventory.json:70057`؛ نتائج إضافية موجودة.

### `tools/dev/local_mode.py`

- الغرض: تحضير وفحص عزل البيانات محليًا؛ ملف `Python`؛ الغرض حسب وصف المصدر: Prepare/check local data isolation without Docker, credentials, or activation.
- الأمر: `python tools/dev/local_mode.py`.
- المدخلات والمخرجات: خيارات `--project-directory`, `--env-file`, `--profile`, `--no-env-resolution`, `--format`, `--compose`, `--fixture-root`, `--university-root`, `--merged-compose`, `--release-env`, `--semantic-tokenizer`, `--output-dir`, `--effective-json`, `--runtime-json`؛ مواضع I/O: `data = yaml.safe_load(compose.read_text(encoding="utf-8"))`؛ `"source_sha256": hashlib.sha256(compose.read_bytes()).hexdigest(),`؛ `digest = hashlib.sha256(json.dumps(effective, sort_keys=True, separators=(",", ":")).encode()).hexdigest()`؛ `value = json.loads(p.read_text(encoding="utf-8"))`؛ `fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)`؛ `parser = argparse.ArgumentParser(description=__doc__)`؛ توجد مواضع إضافية بالمصدر.
- env: لا أسماء ظاهرة في وصول `os.getenv` / `os.environ` المباشر؛ قد تمر إعدادات عبر وحدات أخرى..
- الواجهة العامة: `tools/dev/local_mode.py:37` `ModeError`، `tools/dev/local_mode.py:56` `source`، `tools/dev/local_mode.py:67` `make_contract`، `tools/dev/local_mode.py:147` `override_text`، `tools/dev/local_mode.py:173` `detect`، `tools/dev/local_mode.py:367` `check`، `tools/dev/local_mode.py:428` `main`.
- المراجع بالاسم / القرّاء: `test/inventory/non_rag_inventory.json:4404`، `test/inventory/non_rag_inventory.json:13667`، `test/inventory/non_rag_inventory.json:13668`، `test/inventory/non_rag_inventory.json:70290`، `test/inventory/non_rag_inventory.json:70291`، `test/inventory/non_rag_inventory.json:70303`، `test/inventory/non_rag_inventory.json:70304`، `test/inventory/non_rag_inventory.json:70316`، `test/inventory/non_rag_inventory.json:70317`، `test/inventory/non_rag_inventory.json:70329`، `test/inventory/non_rag_inventory.json:70330`، `test/inventory/non_rag_inventory.json:70342`؛ نتائج إضافية موجودة.

### `tools/dev/local_seed.py`

- الغرض: تعبئة المكتبة المحلية ببيانات LMS؛ ملف `Python`؛ الغرض حسب وصف المصدر: Seed the local library with LMS courses and chapters from a JSON file.
- الأمر: `python tools/dev/local_seed.py`.
- المدخلات والمخرجات: مواضع I/O: `digest = sha256(json.dumps([doctype, name, parent, title, order, published]).encode()).hexdigest()`؛ `seed = SeedFile.model_validate_json(Path(path).read_text(encoding="utf-8"))`.
- env: لا أسماء ظاهرة في وصول `os.getenv` / `os.environ` المباشر؛ قد تمر إعدادات عبر وحدات أخرى..
- الواجهة العامة: `tools/dev/local_seed.py:50` `SeedLesson`، `tools/dev/local_seed.py:56` `SeedChapter`، `tools/dev/local_seed.py:63` `SeedCourse`، `tools/dev/local_seed.py:70` `SeedFile`، `tools/dev/local_seed.py:86` `seed_pages`، `tools/dev/local_seed.py:101` `bind`، `tools/dev/local_seed.py:123` `main`.
- المراجع بالاسم / القرّاء: `test/inventory/non_rag_inventory.json:4405`، `test/inventory/non_rag_inventory.json:13703`، `test/inventory/non_rag_inventory.json:13704`، `test/inventory/non_rag_inventory.json:70602`، `test/inventory/non_rag_inventory.json:70603`، `test/inventory/non_rag_inventory.json:70615`، `test/inventory/non_rag_inventory.json:70616`، `test/inventory/non_rag_inventory.json:70628`، `test/inventory/non_rag_inventory.json:70629`، `test/inventory/non_rag_inventory.json:70641`، `test/inventory/non_rag_inventory.json:70642`، `test/inventory/non_rag_inventory.json:70654`؛ نتائج إضافية موجودة.

### `tools/dev/mobile_doctor.py`

- الغرض: تشخيص إعداد اختبار mobile محليًا؛ ملف `Python`؛ الغرض حسب وصف المصدر: One command that says what is wrong with the local mobile test setup, printing no secret.
- الأمر: `python tools/dev/mobile_doctor.py`.
- المدخلات والمخرجات: خيارات `--site`, `--api`, `--token-file`؛ مواضع I/O: `body = json.loads(path.read_text(encoding="utf-8"))`؛ `parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])`؛ `parser.add_argument("--site", default=DEFAULT_SITE)`؛ `parser.add_argument("--api", default=DEFAULT_API)`؛ `parser.add_argument("--token-file", type=Path, default=DEFAULT_TOKEN_FILE)`.
- env: لا أسماء ظاهرة في وصول `os.getenv` / `os.environ` المباشر؛ قد تمر إعدادات عبر وحدات أخرى..
- الواجهة العامة: `tools/dev/mobile_doctor.py:43` `check_token_file`، `tools/dev/mobile_doctor.py:62` `check_token_on_site`، `tools/dev/mobile_doctor.py:71` `check_ports`، `tools/dev/mobile_doctor.py:83` `check_api_status`، `tools/dev/mobile_doctor.py:94` `main`.
- المراجع بالاسم / القرّاء: `architecture/CATALOG-test.md:5289`، `architecture/CATALOG-test.md:5366`، `architecture/CATALOG-test.md:5367`، `architecture/CATALOG-test.md:5368`، `architecture/CATALOG-test.md:5370`، `architecture/CATALOG-test.md:5371`، `architecture/CATALOG-test.md:5373`، `architecture/CATALOG-test.md:5374`.

### `tools/dev/model_ready.py`

- الغرض: انتظار جاهزية النموذج قبل التشغيل المدفوع؛ ملف `Python`؛ الغرض حسب وصف المصدر: Wait for a verified-ready model before a paid probe or replay (release 2026-11-08, C1).
- الأمر: `python tools/dev/model_ready.py`.
- المدخلات والمخرجات: خيارات `--gateway-url`, `--timeout`, `--poll`؛ مواضع I/O: `parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])`؛ `parser.add_argument("--gateway-url", required=True)`؛ `parser.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT_SECONDS)`؛ `parser.add_argument("--poll", type=float, default=DEFAULT_POLL_SECONDS)`.
- env: لا أسماء ظاهرة في وصول `os.getenv` / `os.environ` المباشر؛ قد تمر إعدادات عبر وحدات أخرى..
- الواجهة العامة: `tools/dev/model_ready.py:36` `ModelNotReady`، `tools/dev/model_ready.py:48` `wait_until_ready`، `tools/dev/model_ready.py:85` `wait_until_ready_sync`، `tools/dev/model_ready.py:91` `main`.
- المراجع بالاسم / القرّاء: `architecture/MODULAR-MONOLITH-PLAN.md:3848`، `architecture/CATALOG-test.md:5289`، `architecture/CATALOG-test.md:5375`، `architecture/CATALOG-test.md:5376`، `architecture/CATALOG-test.md:5378`، `architecture/CATALOG-test.md:5380`، `architecture/CATALOG-test.md:5381`.

### `tools/dev/probe_frappe_access.py`

- الغرض: فحص صلاحيات قراءة حساب Frappe؛ ملف `Python`؛ الغرض حسب وصف المصدر: What one account's OAuth token may READ on the real site, printing only counts and HTTP codes.
- الأمر: `python tools/dev/probe_frappe_access.py`.
- المدخلات والمخرجات: خيارات `--site`, `--token-file`؛ مواضع I/O: `token = str(json.loads(path.read_text(encoding="utf-8")).get("access_token") or "").strip()`؛ `params = {"fields": json.dumps(["name"]), "limit_page_length": str(LIMIT)}`؛ `params["filters"] = json.dumps([[own_field, "=", user]])`؛ `parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])`؛ `parser.add_argument("--site", required=True, help="e.g. https://motc.albasarcamp.org")`؛ `parser.add_argument("--token-file", type=Path, required=True, help="a JSON file get_mobile_test_token.py saved")`.
- env: لا أسماء ظاهرة في وصول `os.getenv` / `os.environ` المباشر؛ قد تمر إعدادات عبر وحدات أخرى..
- الواجهة العامة: `tools/dev/probe_frappe_access.py:46` `read_token`، `tools/dev/probe_frappe_access.py:56` `site_origin`، `tools/dev/probe_frappe_access.py:63` `probe`، `tools/dev/probe_frappe_access.py:87` `main`.
- المراجع بالاسم / القرّاء: `architecture/CATALOG-test.md:5289`، `architecture/CATALOG-test.md:5382`، `architecture/CATALOG-test.md:5383`، `architecture/CATALOG-test.md:5384`، `architecture/CATALOG-test.md:5386`، `architecture/CATALOG-test.md:5387`، `architecture/CATALOG-test.md:5389`، `architecture/CATALOG-test.md:5390`.

### `tools/dev/provision_non_rag_mariadb.py`

- الغرض: إنشاء وإزالة schema اختبار MariaDB المؤقت؛ ملف `Python`؛ الغرض حسب وصف المصدر: Provision and dispose the throwaway MariaDB schema the test suite uses.
- الأمر: `python tools/dev/provision_non_rag_mariadb.py`.
- المدخلات والمخرجات: خيارات `--filter`, `--format`, `--detach`, `--name`, `--publish`, `--tmpfs`, `--env`, `--character-set-server`, `--collation-server`, `--skip-character-set-client-handshake`, `--schema`, `--port`, `--timeout`, `--no-container`, `--password-env`؛ مواضع I/O: `text = COMPOSE.read_text(encoding="utf-8")`؛ `return json.loads(CONFIG_PATH.read_text(encoding="utf-8"))`؛ `descriptor = os.open(CONFIG_PATH, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)`؛ `json.dump(payload, handle, indent=2, sort_keys=True)`؛ `parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)`؛ `up.add_argument("--schema", default=DEFAULT_SCHEMA)`؛ توجد مواضع إضافية بالمصدر.
- env: `DATABASE_URL`, `NON_RAG_MARIADB_CONFIG`, `NON_RAG_MARIADB_CONFIRM`.
- الواجهة العامة: `tools/dev/provision_non_rag_mariadb.py:75` `ProvisionError`، `tools/dev/provision_non_rag_mariadb.py:227` `command_up`، `tools/dev/provision_non_rag_mariadb.py:313` `command_down`، `tools/dev/provision_non_rag_mariadb.py:334` `command_env`، `tools/dev/provision_non_rag_mariadb.py:351` `command_status`، `tools/dev/provision_non_rag_mariadb.py:365` `main`.
- المراجع بالاسم / القرّاء: `test/conftest.py:7`، `test/conftest.py:91`، `test/conftest.py:92`، `test/tools/test_non_rag_mariadb_harness.py:104`، `test/tools/dev/test_provision_non_rag_mariadb.py:5`، `test/inventory/non_rag_coverage_report-20261006.json:117107`، `test/inventory/non_rag_inventory.json:4406`، `test/inventory/non_rag_inventory.json:13725`، `test/inventory/non_rag_inventory.json:13726`، `test/inventory/non_rag_inventory.json:70719`، `test/inventory/non_rag_inventory.json:70720`، `test/inventory/non_rag_inventory.json:70732`؛ نتائج إضافية موجودة.

### `tools/dev/staging_mobile_auth_check.py`

- الغرض: فحص mobile token في staging؛ ملف `Python`؛ الغرض حسب وصف المصدر: Check a real staging mobile token against Frappe and our local API, printing no secret.
- الأمر: `python tools/dev/staging_mobile_auth_check.py`.
- المدخلات والمخرجات: خيارات `--site`, `--api`, `--course`, `--question`, `--token-file`, `--upload`, `--image`, `--read-only`, `--wait`؛ مواضع I/O: `with open(token_file, encoding="utf-8") as handle:`؛ `token = str(json.load(handle).get("access_token") or "").strip()`؛ `print(f"  message = {json.loads(json.loads(body['_server_messages'])[0])['message']!r}")`؛ `("image", (image.name, image.read_bytes(), "application/octet-stream")) for image in images`؛ `files = [("file", (path.name, path.read_bytes(), _MEDIA_TYPES.get(path.suffix.lower(), "application/octet-stream")))`؛ `parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])`؛ توجد مواضع إضافية بالمصدر.
- env: لا أسماء ظاهرة في وصول `os.getenv` / `os.environ` المباشر؛ قد تمر إعدادات عبر وحدات أخرى..
- الواجهة العامة: `tools/dev/staging_mobile_auth_check.py:85` `introspect`، `tools/dev/staging_mobile_auth_check.py:102` `logged_user`، `tools/dev/staging_mobile_auth_check.py:127` `ask`، `tools/dev/staging_mobile_auth_check.py:161` `upload`، `tools/dev/staging_mobile_auth_check.py:190` `read_checks`، `tools/dev/staging_mobile_auth_check.py:221` `main`.
- المراجع بالاسم / القرّاء: `test/inventory/non_rag_inventory.json:4407`، `test/inventory/non_rag_inventory.json:13754`، `test/inventory/non_rag_inventory.json:13755`، `test/inventory/non_rag_inventory.json:70940`، `test/inventory/non_rag_inventory.json:70941`، `test/inventory/non_rag_inventory.json:70953`، `test/inventory/non_rag_inventory.json:70954`، `test/inventory/non_rag_inventory.json:70966`، `test/inventory/non_rag_inventory.json:70967`، `test/inventory/non_rag_inventory.json:70979`، `test/inventory/non_rag_inventory.json:70980`، `test/inventory/non_rag_inventory.json:70992`؛ نتائج إضافية موجودة.

### `tools/dev/turn_analysis_cases.json`

- النوع والحجم: `.json`؛ 26370 bytes. مؤشر المحتوى: `"version": 1,`. يُستخدم كمدخل بيانات؛ لا يُشغّل مباشرة.
- المراجع بالاسم / القرّاء: `tools/dev/harness_eval/build_cases_v2.py:16`، `tools/dev/harness_eval/build_cases_v2.py:243`، `test/tools/dev/test_turn_analysis_cases.py:10`، `scr/shared/prompts/attachment.py:17`، `architecture/CATALOG-tools-load.md:271`.

### `tools/dev_console/__init__.py`

- الغرض: حزمة console محلي لتوقيع طلبات Raven؛ ملف `Python`؛ الغرض حسب وصف المصدر: Local development signing console for the isolated Raven API (synthetic site only).
- الأمر: `لا تشغيل مستقل ظاهر؛ يُستورد كـ module أو يُستخدم عبر المستدعي.`.
- المدخلات والمخرجات: عبر معاملات الواجهة وقيم الإرجاع؛ لا يظهر I/O مباشر بالنمط المفحوص.
- env: لا أسماء ظاهرة في وصول `os.getenv` / `os.environ` المباشر؛ قد تمر إعدادات عبر وحدات أخرى..
- الواجهة العامة: لا تعريفات عامة على المستوى الأعلى..
- المراجع بالاسم / القرّاء: `tools/production/press_rc2/COMMANDS_REVIEW.ar.md:22`، `test/tools/answer_evaluation/test___main__.py:391`، `test/tools/production/test_release_scripts.py:751`، `test/scr/test_prompt_budget.py:164`، `test/scr/shared/prompts/test_prompts.py:54`، `test/scr/integrations/test_lms_contract.py:163`، `test/scr/gpu_modal/test_prepare2.py:482`، `test/scr/gpu_modal/test_prepare2.py:516`، `test/scr/routes/test___init__.py:1`، `test/boundaries/import_baseline.json:427`، `test/boundaries/import_baseline.json:428`، `test/boundaries/import_baseline.json:431`؛ نتائج إضافية موجودة.

### `tools/dev_console/__main__.py`

- الغرض: نقطة تشغيل console وingress؛ ملف `Python`؛ الغرض حسب وصف المصدر: ``python -m tools.dev_console serve|ingress``.
- الأمر: `python -m tools.dev_console`.
- المدخلات والمخرجات: خيارات `--uds`, `--host`, `--port`؛ مواضع I/O: `parser = argparse.ArgumentParser(prog="python -m tools.dev_console", description="Raven dev signing console")`؛ `serve.add_argument("--host", default=BIND_HOST)`؛ `serve.add_argument("--port", type=int, default=BIND_PORT)`؛ `serve.add_argument("--uds", default=None, help="listen on this Unix socket instead of TCP (compose service)")`.
- env: لا أسماء ظاهرة في وصول `os.getenv` / `os.environ` المباشر؛ قد تمر إعدادات عبر وحدات أخرى..
- الواجهة العامة: `tools/dev_console/__main__.py:28` `require_private_socket_path`، `tools/dev_console/__main__.py:54` `main`.
- المراجع بالاسم / القرّاء: `tools/lms_content/__init__.py:4`، `test/tools/answer_evaluation/test___main__.py:391`، `test/tools/answer_evaluation/test_export.py:172`، `test/tools/answer_evaluation/test_export.py:223`، `test/inventory/non_rag_inventory.py:1224`، `test/inventory/non_rag_inventory.py:1227`، `test/inventory/non_rag_inventory.py:1438`، `test/inventory/non_rag_inventory.py:1439`، `test/inventory/non_rag_inventory.py:1440`، `test/inventory/non_rag_inventory.py:1441`، `test/inventory/non_rag_inventory.py:1442`، `test/inventory/non_rag_inventory.py:1443`؛ نتائج إضافية موجودة.

### `tools/dev_console/app.py`

- الغرض: تطبيق ASGI للواجهة وترحيل التوقيع وعرض chunks؛ ملف `Python`؛ الغرض حسب وصف المصدر: The console's ASGI application: Swagger UI, the signing relay and the chunk view.
- الأمر: `لا تشغيل مستقل ظاهر؛ يُستورد كـ module أو يُستخدم عبر المستدعي.`.
- المدخلات والمخرجات: عبر معاملات الواجهة وقيم الإرجاع؛ لا يظهر I/O مباشر بالنمط المفحوص.
- env: لا أسماء ظاهرة في وصول `os.getenv` / `os.environ` المباشر؛ قد تمر إعدادات عبر وحدات أخرى..
- الواجهة العامة: `tools/dev_console/app.py:72` `refusal`، `tools/dev_console/app.py:177` `annotate_openapi`، `tools/dev_console/app.py:226` `create_console_app`.
- المراجع بالاسم / القرّاء: `tools/loadtests/rag_workload.py:49`، `tools/loadtests/rag_workload.py:454`، `tools/loadtests/README.md:111`، `tools/fastapi_modal_local/provision_runtime.py:18`، `test/scr/integrations/test_lms_sync_app.py:1`، `test/scr/integrations/test_raven_chat_app.py:5`، `test/scr/gpu_modal/test_prepare2.py:741`، `test/scr/gpu_modal/test_prepare2.py:747`، `test/scr/gpu_modal/test_prepare2.py:783`، `test/scr/gpu_modal/test_prepare2.py:784`، `test/scr/gpu_modal/gateway/test_app_trace_propagation.py:3`، `test/boundaries/import_baseline.json:171`؛ نتائج إضافية موجودة.

### `tools/dev_console/chunks.py`

- الغرض: قراءة chunks من Qdrant وmanifest قاعدة البيانات؛ ملف `Python`؛ الغرض حسب وصف المصدر: Read-only views of a library version's chunks: Qdrant points and the DB manifest.
- الأمر: `لا تشغيل مستقل ظاهر؛ يُستورد كـ module أو يُستخدم عبر المستدعي.`.
- المدخلات والمخرجات: مواضع I/O: `decoded = json.loads(manifest)`.
- env: لا أسماء ظاهرة في وصول `os.getenv` / `os.environ` المباشر؛ قد تمر إعدادات عبر وحدات أخرى..
- الواجهة العامة: `tools/dev_console/chunks.py:63` `QdrantChunkReader`، `tools/dev_console/chunks.py:116` `read_only_statement`، `tools/dev_console/chunks.py:122` `make_read_only_engine`، `tools/dev_console/chunks.py:150` `manifest_chunks`، `tools/dev_console/chunks.py:203` `DatabaseChunkReader`، `tools/dev_console/chunks.py:298` `summarize_lengths`.
- المراجع بالاسم / القرّاء: `test/inventory/non_rag_inventory.py:1810`، `test/inventory/non_rag_inventory.py:1868`، `test/inventory/non_rag_inventory.py:1873`، `test/inventory/non_rag_inventory.py:1876`، `test/inventory/non_rag_inventory.py:1879`، `test/inventory/non_rag_inventory.py:1882`، `test/inventory/non_rag_inventory.py:1885`، `test/inventory/non_rag_inventory.py:1888`، `test/inventory/non_rag_inventory.json:1400`، `test/inventory/non_rag_inventory.json:1401`، `test/inventory/non_rag_inventory.json:1410`، `test/inventory/non_rag_inventory.json:1411`؛ نتائج إضافية موجودة.

### `tools/dev_console/config.py`

- الغرض: إعدادات وحدود console المحلي؛ ملف `Python`؛ الغرض حسب وصف المصدر: Fixed facts and environment settings of the local dev signing console.
- الأمر: `لا تشغيل مستقل ظاهر؛ يُستورد كـ module أو يُستخدم عبر المستدعي.`.
- المدخلات والمخرجات: عبر معاملات الواجهة وقيم الإرجاع؛ لا يظهر I/O مباشر بالنمط المفحوص.
- env: لا أسماء ظاهرة في وصول `os.getenv` / `os.environ` المباشر؛ قد تمر إعدادات عبر وحدات أخرى..
- الواجهة العامة: `tools/dev_console/config.py:51` `ConsoleConfigurationError`، `tools/dev_console/config.py:55` `require_loopback_bind`، `tools/dev_console/config.py:67` `require_local_site`، `tools/dev_console/config.py:90` `require_api_url`، `tools/dev_console/config.py:105` `require_api_authority`، `tools/dev_console/config.py:112` `require_local_qdrant_url`، `tools/dev_console/config.py:119` `require_local_database_url`، `tools/dev_console/config.py:131` `validate_synthetic_user`، `tools/dev_console/config.py:138` `validate_channel`، `tools/dev_console/config.py:145` `Identity`، `tools/dev_console/config.py:175` `identity_by_key`، `tools/dev_console/config.py:183` `ConsoleSettings`.
- المراجع بالاسم / القرّاء: `tools/loadtests/rag_workload.py:19`، `tools/loadtests/rag_workload.py:21`، `tools/loadtests/rag_workload.py:49`، `tools/loadtests/rag_locust_common.py:45`، `tools/loadtests/rag_locust_common.py:46`، `tools/loadtests/README.md:81`، `tools/loadtests/README.md:124`، `tools/loadtests/rag_loadtest_guard.py:52`، `tools/ops/db_connection_budget.py:29`، `tools/check_modal_runtime_cost.py:58`، `test/scr/stores/embeddings/test_batching.py:338`، `test/scr/stores/embeddings/test_batching.py:355`؛ نتائج إضافية موجودة.

### `tools/dev_console/ingress.py`

- الغرض: تمرير TCP إلى Unix socket ثابت؛ ملف `Python`؛ الغرض حسب وصف المصدر: TCP ingress for the containerised console: one fixed port to one fixed Unix socket.
- الأمر: `لا تشغيل مستقل ظاهر؛ يُستورد كـ module أو يُستخدم عبر المستدعي.`.
- المدخلات والمخرجات: عبر معاملات الواجهة وقيم الإرجاع؛ لا يظهر I/O مباشر بالنمط المفحوص.
- env: لا أسماء ظاهرة في وصول `os.getenv` / `os.environ` المباشر؛ قد تمر إعدادات عبر وحدات أخرى..
- الواجهة العامة: `tools/dev_console/ingress.py:35` `IngressRefused`، `tools/dev_console/ingress.py:39` `require_container_ingress`، `tools/dev_console/ingress.py:50` `relay`، `tools/dev_console/ingress.py:58` `forward`، `tools/dev_console/ingress.py:83` `serve`، `tools/dev_console/ingress.py:92` `main`.
- المراجع بالاسم / القرّاء: `tools/dev_console/__main__.py:5`، `test/inventory/non_rag_inventory.py:1811`، `test/inventory/non_rag_inventory.py:1913`، `test/inventory/non_rag_inventory.py:1916`، `test/inventory/non_rag_inventory.json:1465`، `test/inventory/non_rag_inventory.json:1466`، `test/inventory/non_rag_inventory.json:1467`، `test/inventory/non_rag_inventory.json:1469`، `test/inventory/non_rag_inventory.json:1470`، `test/inventory/non_rag_inventory.json:4413`، `test/inventory/non_rag_inventory.json:14029`، `test/inventory/non_rag_inventory.json:14035`؛ نتائج إضافية موجودة.

### `tools/dev_console/signing.py`

- الغرض: توقيع الطلبات بمفاتيح bridge؛ ملف `Python`؛ الغرض حسب وصف المصدر: Sign a relayed request exactly as the Raven bridge does, from bridge keyrings.
- الأمر: `لا تشغيل مستقل ظاهر؛ يُستورد كـ module أو يُستخدم عبر المستدعي.`.
- المدخلات والمخرجات: عبر معاملات الواجهة وقيم الإرجاع؛ لا يظهر I/O مباشر بالنمط المفحوص.
- env: لا أسماء ظاهرة في وصول `os.getenv` / `os.environ` المباشر؛ قد تمر إعدادات عبر وحدات أخرى..
- الواجهة العامة: `tools/dev_console/signing.py:37` `SigningUnavailable`، `tools/dev_console/signing.py:41` `ClaimsRefused`، `tools/dev_console/signing.py:50` `Claims`، `tools/dev_console/signing.py:55` `purpose_for_path`، `tools/dev_console/signing.py:62` `claims_for`، `tools/dev_console/signing.py:111` `ConsoleSigner`.
- المراجع بالاسم / القرّاء: `test/inventory/non_rag_inventory.py:1809`، `test/inventory/non_rag_inventory.py:1849`، `test/inventory/non_rag_inventory.py:1853`، `test/inventory/non_rag_inventory.py:1856`، `test/inventory/non_rag_inventory.py:1861`، `test/inventory/non_rag_inventory.py:1864`، `test/inventory/non_rag_inventory.json:1472`، `test/inventory/non_rag_inventory.json:1473`، `test/inventory/non_rag_inventory.json:1475`، `test/inventory/non_rag_inventory.json:1479`، `test/inventory/non_rag_inventory.json:1480`، `test/inventory/non_rag_inventory.json:1481`؛ نتائج إضافية موجودة.

### `tools/langsmith_verification/__init__.py`

- الغرض: حزمة أدوات التحقق من LangSmith؛ ملف `Python`؛ الغرض حسب وصف المصدر: Explicit LangSmith verification tools; importing this namespace performs no I/O.
- الأمر: `لا تشغيل مستقل ظاهر؛ يُستورد كـ module أو يُستخدم عبر المستدعي.`.
- المدخلات والمخرجات: عبر معاملات الواجهة وقيم الإرجاع؛ لا يظهر I/O مباشر بالنمط المفحوص.
- env: لا أسماء ظاهرة في وصول `os.getenv` / `os.environ` المباشر؛ قد تمر إعدادات عبر وحدات أخرى..
- الواجهة العامة: لا تعريفات عامة على المستوى الأعلى..
- المراجع بالاسم / القرّاء: `tools/production/press_rc2/COMMANDS_REVIEW.ar.md:22`، `test/tools/answer_evaluation/test___main__.py:391`، `test/tools/production/test_release_scripts.py:751`، `test/scr/test_prompt_budget.py:164`، `test/scr/shared/prompts/test_prompts.py:54`، `test/scr/integrations/test_lms_contract.py:163`، `test/scr/gpu_modal/test_prepare2.py:482`، `test/scr/gpu_modal/test_prepare2.py:516`، `test/scr/routes/test___init__.py:1`، `test/boundaries/import_baseline.json:427`، `test/boundaries/import_baseline.json:428`، `test/boundaries/import_baseline.json:431`؛ نتائج إضافية موجودة.

### `tools/langsmith_verification/langsmith_linkage.py`

- الغرض: قراءة ربط LangSmith مع رفض الحالات غير المثبتة؛ ملف `Python`؛ الغرض حسب وصف المصدر: Explicit, fail-closed LangSmith readback; no client construction or generation.
- الأمر: `لا تشغيل مستقل ظاهر؛ يُستورد كـ module أو يُستخدم عبر المستدعي.`.
- المدخلات والمخرجات: مواضع I/O: `data = json.dumps(value, ensure_ascii=True, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("ascii")`؛ `fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)`؛ `data = json.loads(raw, object_pairs_hook=_unique_pairs)`.
- env: لا أسماء ظاهرة في وصول `os.getenv` / `os.environ` المباشر؛ قد تمر إعدادات عبر وحدات أخرى..
- الواجهة العامة: `tools/langsmith_verification/langsmith_linkage.py:45` `LinkageRefused`، `tools/langsmith_verification/langsmith_linkage.py:108` `canonical_bytes`، `tools/langsmith_verification/langsmith_linkage.py:115` `canonical_sha256`، `tools/langsmith_verification/langsmith_linkage.py:164` `VerificationRequest`، `tools/langsmith_verification/langsmith_linkage.py:180` `ReadPolicy`، `tools/langsmith_verification/langsmith_linkage.py:470` `verify_linkage`، `tools/langsmith_verification/langsmith_linkage.py:531` `write_verification_receipt`.
- المراجع بالاسم / القرّاء: `test/inventory/non_rag_inventory.json:4443`، `test/inventory/non_rag_inventory.json:14746`، `test/inventory/non_rag_inventory.json:14747`، `test/inventory/non_rag_inventory.json:74806`، `test/inventory/non_rag_inventory.json:74807`، `test/inventory/non_rag_inventory.json:74819`، `test/inventory/non_rag_inventory.json:74820`، `test/inventory/non_rag_inventory.json:74832`، `test/inventory/non_rag_inventory.json:74833`، `test/inventory/non_rag_inventory.json:74845`، `test/inventory/non_rag_inventory.json:74846`، `test/inventory/non_rag_inventory.json:74858`؛ نتائج إضافية موجودة.

### `tools/langsmith_verification/langsmith_live.py`

- الغرض: التحقق المحدود من LangSmith بمدخلات مصرح بها؛ ملف `Python`؛ الغرض حسب وصف المصدر: Explicit, bounded LangSmith verification; never generates an answer.
- الأمر: `python tools/langsmith_verification/langsmith_live.py`.
- المدخلات والمخرجات: خيارات `--child`, `--input-manifest`, `--input-sha256`, `--commit`, `--api-origin`, `--output-directory`, `--operation-id`, `--api-key-file`, `--execute`؛ مواضع I/O: `value = json.loads(data, object_pairs_hook=linkage._unique_pairs,`؛ `fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)`؛ `"receipt_name": path.name, "receipt_sha256": hashlib.sha256(path.read_bytes()).hexdigest(),`؛ `fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)`؛ `status = json_object(status_path.read_bytes())`؛ `parser = argparse.ArgumentParser(description=__doc__)`؛ توجد مواضع إضافية بالمصدر.
- env: `LANGSMITH_CONFIG_FILE`.
- الواجهة العامة: `tools/langsmith_verification/langsmith_live.py:54` `LiveRefused`، `tools/langsmith_verification/langsmith_live.py:58` `require`، `tools/langsmith_verification/langsmith_live.py:63` `json_object`، `tools/langsmith_verification/langsmith_live.py:73` `origin`، `tools/langsmith_verification/langsmith_live.py:80` `uuid_text`، `tools/langsmith_verification/langsmith_live.py:89` `private_directory`، `tools/langsmith_verification/langsmith_live.py:96` `read_json_artifact`، `tools/langsmith_verification/langsmith_live.py:100` `artifact`، `tools/langsmith_verification/langsmith_live.py:107` `Inputs`، `tools/langsmith_verification/langsmith_live.py:113` `load_inputs`، `tools/langsmith_verification/langsmith_live.py:277` `feedback_value`، `tools/langsmith_verification/langsmith_live.py:283` `ScopedSession`، `tools/langsmith_verification/langsmith_live.py:431` `create_client`، `tools/langsmith_verification/langsmith_live.py:468` `child`، `tools/langsmith_verification/langsmith_live.py:520` `stop_owned`، `tools/langsmith_verification/langsmith_live.py:609` `execute`، `tools/langsmith_verification/langsmith_live.py:626` `main`.
- المراجع بالاسم / القرّاء: `test/inventory/non_rag_inventory.json:4444`، `test/inventory/non_rag_inventory.json:14787`، `test/inventory/non_rag_inventory.json:14788`، `test/inventory/non_rag_inventory.json:75196`، `test/inventory/non_rag_inventory.json:75197`، `test/inventory/non_rag_inventory.json:75209`، `test/inventory/non_rag_inventory.json:75210`، `test/inventory/non_rag_inventory.json:75222`، `test/inventory/non_rag_inventory.json:75223`، `test/inventory/non_rag_inventory.json:75235`، `test/inventory/non_rag_inventory.json:75236`، `test/inventory/non_rag_inventory.json:75248`؛ نتائج إضافية موجودة.

### `tools/langsmith_verification/receipt_collection.py`

- الغرض: جمع receipt خالٍ من النص عبر adapter محقون؛ ملف `Python`؛ الغرض حسب وصف المصدر: Collect one text-free export receipt through an explicitly injected adapter.
- الأمر: `لا تشغيل مستقل ظاهر؛ يُستورد كـ module أو يُستخدم عبر المستدعي.`.
- المدخلات والمخرجات: مواضع I/O: `return json.dumps(value, ensure_ascii=True, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("ascii")`؛ `value = json.loads(raw, object_pairs_hook=_pairs, parse_constant=reject_constant)`؛ `fd = os.open(path.anchor, os.O_RDONLY | os.O_DIRECTORY)`؛ `child = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)`؛ `fd = os.open(artifact.path.name, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=parent)`؛ `out = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=fd)`.
- env: لا أسماء ظاهرة في وصول `os.getenv` / `os.environ` المباشر؛ قد تمر إعدادات عبر وحدات أخرى..
- الواجهة العامة: `tools/langsmith_verification/receipt_collection.py:33` `EvidenceRefused`، `tools/langsmith_verification/receipt_collection.py:37` `require`، `tools/langsmith_verification/receipt_collection.py:42` `guarded_call`، `tools/langsmith_verification/receipt_collection.py:56` `keys`، `tools/langsmith_verification/receipt_collection.py:61` `digest`، `tools/langsmith_verification/receipt_collection.py:66` `uuid_text`، `tools/langsmith_verification/receipt_collection.py:79` `uint`، `tools/langsmith_verification/receipt_collection.py:84` `moment`، `tools/langsmith_verification/receipt_collection.py:95` `canonical`، `tools/langsmith_verification/receipt_collection.py:99` `sha`، `tools/langsmith_verification/receipt_collection.py:111` `parse_json`، `tools/langsmith_verification/receipt_collection.py:125` `Artifact`، `tools/langsmith_verification/receipt_collection.py:148` `read_artifact`، `tools/langsmith_verification/receipt_collection.py:170` `write_private`، `tools/langsmith_verification/receipt_collection.py:230` `validate_export_envelope`، `tools/langsmith_verification/receipt_collection.py:276` `validate_export_receipt`، `tools/langsmith_verification/receipt_collection.py:336` `ReceiptSource`، `tools/langsmith_verification/receipt_collection.py:352` `collect_receipt`.
- المراجع بالاسم / القرّاء: `tools/langsmith_verification/langsmith_live.py:175`، `test/tools/langsmith_verification/test_rehearsal_linkage.py:25`، `test/inventory/non_rag_inventory.json:4445`، `test/inventory/non_rag_inventory.json:14830`، `test/inventory/non_rag_inventory.json:14831`، `test/inventory/non_rag_inventory.json:75599`، `test/inventory/non_rag_inventory.json:75600`، `test/inventory/non_rag_inventory.json:75612`، `test/inventory/non_rag_inventory.json:75613`، `test/inventory/non_rag_inventory.json:75625`، `test/inventory/non_rag_inventory.json:75626`، `test/inventory/non_rag_inventory.json:75638`؛ نتائج إضافية موجودة.

### `tools/langsmith_verification/rehearsal_evidence.py`

- الغرض: رصد دليل سؤال تجريبي أُرسل مسبقًا؛ ملف `Python`؛ الغرض حسب وصف المصدر: Observe an already-sent synthetic question in the local nopatch rehearsal.
- الأمر: `لا تشغيل مستقل ظاهر؛ يُستورد كـ module أو يُستخدم عبر المستدعي.`.
- المدخلات والمخرجات: عبر معاملات الواجهة وقيم الإرجاع؛ لا يظهر I/O مباشر بالنمط المفحوص.
- env: لا أسماء ظاهرة في وصول `os.getenv` / `os.environ` المباشر؛ قد تمر إعدادات عبر وحدات أخرى..
- الواجهة العامة: `tools/langsmith_verification/rehearsal_evidence.py:33` `Transport`، `tools/langsmith_verification/rehearsal_evidence.py:39` `ObservationRequest`، `tools/langsmith_verification/rehearsal_evidence.py:65` `canonical_reply`، `tools/langsmith_verification/rehearsal_evidence.py:73` `text_summary`، `tools/langsmith_verification/rehearsal_evidence.py:96` `frappe_moment`، `tools/langsmith_verification/rehearsal_evidence.py:291` `observe`، `tools/langsmith_verification/rehearsal_evidence.py:342` `bind_evaluation`.
- المراجع بالاسم / القرّاء: `tools/langsmith_verification/langsmith_live.py:174`، `test/tools/langsmith_verification/test_rehearsal_linkage.py:24`، `test/inventory/non_rag_inventory.json:4446`، `test/inventory/non_rag_inventory.json:14868`، `test/inventory/non_rag_inventory.json:14869`، `test/inventory/non_rag_inventory.json:75989`، `test/inventory/non_rag_inventory.json:75990`، `test/inventory/non_rag_inventory.json:76002`، `test/inventory/non_rag_inventory.json:76003`، `test/inventory/non_rag_inventory.json:76015`، `test/inventory/non_rag_inventory.json:76016`، `test/inventory/non_rag_inventory.json:76028`؛ نتائج إضافية موجودة.

## مسؤوليات المجلدات وأمثلة التشغيل الموثقة

- `tools/dev`: أدوات تشغيل backend محلي، فحوص mobile، تقارير السعة، والتقييم والتجارب. مثال موثق: `python tools/dev/local_backend.py init` ثم حسب الحاجة `python tools/dev/local_backend.py up`، كما في `tools/dev/local_backend.py:16`؛ لكل أداة شروطها ومدخلاتها المبينة أعلاه.
- `tools/dev/harness_eval`: بناء corpus وassets وتشغيل variants ومقارنة الاسترجاع واحتساب النتائج؛ المثال المحلي `python tools/dev/harness_eval/run.py --variant v0 --dry-run` (`tools/dev/harness_eval/run.py:3`).
- `tools/dev/harness_eval/tests`: اختبارات corpus وrunner والمقارنة؛ الأمر `.venv/bin/python -m pytest tools/dev/harness_eval/tests -q` (`tools/dev/harness_eval/tests/test_runner.py:3`).
- `tools/dev_console`: console محلي لتوقيع الطلبات وعرض chunks؛ الأمر `python -m tools.dev_console serve` أو `python -m tools.dev_console ingress` (`tools/dev_console/__main__.py:1`).
- `tools/answer_evaluation`: التحقق من مجموعات التقييم وتصديرها واحتساب النتائج دون اتصال؛ الأمر `python -m tools.answer_evaluation validate --set FILE`، وأوامر `export` و`score` مذكورة في `tools/answer_evaluation/__main__.py:1`؛ معاينة prompt بالأمر `python -m tools.answer_evaluation.prompt_preview` (`tools/answer_evaluation/prompt_preview.py:1`).
- `tools/answer_evaluation/sets`: مجموعات YAML وfixture JSON تُقرأ عبر أدوات التقييم؛ مثال `python -m tools.answer_evaluation validate --set tools/answer_evaluation/sets/citation-v7.seed.yaml` (`tools/answer_evaluation/sets/citation-v7.seed.yaml:24`).
- `tools/langsmith_verification`: جمع الأدلة والتحقق من ربط LangSmith؛ نقطة CLI هي `python -m tools.langsmith_verification.langsmith_live --input-manifest FILE --input-sha256 HASH --commit COMMIT --api-origin ORIGIN --output-directory DIR` (`tools/langsmith_verification/langsmith_live.py:626`). دون `--execute` يتحقق من المدخلات محليًا فقط.

ملاحظات القراءة: الملفات التي تتجاوز 100KB لم تُقرأ كاملة؛ ونتائج البحث النصي عن اسم الملف دليل على الإحالة وليست دائمًا دليل تنفيذ أو قراءة. المدخلات والمخرجات المستخلصة من أنماط I/O لا تشمل بالضرورة العمليات الممررة إلى dependencies، وقائمة env تقتصر على الوصول المباشر بالأسماء الحرفية.
