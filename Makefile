# The single entry point for every check, local and CI.
#
# A developer runs `make <target>`. CI runs the SAME targets (see
# .github/workflows/*.yml and docs/process/branch-protection.md). There is
# deliberately no second invocation path, because a check that CI runs
# differently from the developer is a check nobody trusts.
#
# Only ONE lint target is a gate: `make lint-ratchet`. Its rule: no contract's
# violation count, and no (rule, module pair) inside it, may rise above the
# recorded baseline (test/boundaries/import_baseline.json); `unmapped_path`
# and `private_name_import` stay at 0. `lint-ruff` and `lint-imports` REPORT
# until P6 closes the boundaries.
#
# The numbers live in import_baseline.json and in `make lint-report`, not here:
# re-measure rather than trust any figure written in a comment.
#
# `lint*` is static analysis: nothing imports application modules, reads
# settings, opens a database, starts a compose stack or reaches a paid
# provider. `test` runs the suite (MariaDB tests skip without a configured
# disposable schema); `test-mariadb` needs one (`tools/dev/provision_non_rag_mariadb.py`);
# `image*` need Docker. No target deploys, pushes, or calls a paid model.
#
# CI sets PY=python (no .venv on a runner); locally PY defaults to the venv.

PY ?= .venv/bin/python
# Where coverage data and reports land; .cache/ is gitignored.
COV_DIR ?= .cache/coverage
# Where the acceptance runner writes its receipt. The runner refuses an
# existing directory, so a local run gets a fresh timestamped one.
ACCEPTANCE_OUT ?= .cache/rag-acceptance-$(shell date -u +%Y%m%dT%H%M%SZ)
ACCEPTANCE_MANIFEST ?= docs/implementation/local-rag-acceptance.manifest.json
# The API image CI builds; the release workflow overrides the tag.
IMAGE ?= rag-api:local
GITLEAKS ?= gitleaks

.PHONY: help lint lint-ruff lint-imports lint-ratchet lint-report baseline \
	test-boundaries test test-mariadb coverage-total acceptance-validate \
	acceptance image image-smoke secret-scan check-workflows untracked-deps ci

help:
	@echo "make lint            - run every boundary check (ratchet gates, the rest report)"
	@echo "make lint-ruff       - ruff, reporting only (includes TID252 and BLE001)"
	@echo "make lint-imports    - import-linter contracts, reporting only"
	@echo "make lint-ratchet    - THE GATE: boundary violation count may never increase"
	@echo "make lint-report     - print the measured counts, cycles and in-function imports"
	@echo "make baseline        - regenerate test/boundaries/import_baseline.json (reviewed changes only)"
	@echo "make test-boundaries - run the boundary and inventory test suites"
	@echo "make test            - full pytest suite; MariaDB tests skip without a schema"
	@echo "make test-mariadb    - full suite on the disposable MariaDB, with coverage (report only)"
	@echo "make acceptance      - full suite through the reviewed offline acceptance runner"
	@echo "make image           - build the API image (infrastructure/raven_isolated/api.Dockerfile)"
	@echo "make image-smoke     - import scr.main inside the image with no network"
	@echo "make secret-scan     - gitleaks over git history with the repository config"
	@echo "make check-workflows - workflows parse; no registry login/push/deploy; SHA pins; paths exist"
	@echo "make untracked-deps  - list files the workflows need that git does not track yet"
	@echo "make ci              - lint + check-workflows + test: the minimum before review"

lint: lint-ruff lint-imports lint-ratchet

# `--exit-zero`: reporting only until P6 removes this flag.
lint-ruff:
	@echo "== ruff (report only) =="
	@"$(PY)" -m ruff check --exit-zero --statistics . || true

# `-`: reporting only until P6 removes it.
lint-imports:
	@echo "== import-linter (report only) =="
	-@"$(PY)" -c 'from importlinter.cli import lint_imports_command; lint_imports_command()'

# The one enforced lint rule.
lint-ratchet:
	@echo "== boundary ratchet (enforced) =="
	@"$(PY)" -m test.boundaries.baseline

lint-report:
	@"$(PY)" -m test.boundaries.report

baseline:
	@"$(PY)" -m test.boundaries.baseline --write

test-boundaries:
	@"$(PY)" -m pytest test/boundaries test/inventory -q

# The whole suite (pytest.ini: testpaths = test, sockets disabled). Without
# NON_RAG_MARIADB_CONFIG the MariaDB-marked tests are SKIPPED and the census
# banner says so; the bar is 0 failed.
test:
	@"$(PY)" -m pytest -q

# The whole suite, test/api_flow included, against the disposable MariaDB.
# NON_RAG_MARIADB_REQUIRED=1 makes an unconfigured run ABORT instead of
# skipping, so this target can never pass while the MariaDB set did not run.
# The caller supplies NON_RAG_MARIADB_CONFIG and NON_RAG_MARIADB_CONFIRM
# (`eval "$$(python tools/dev/provision_non_rag_mariadb.py env)"`).
# Coverage is REPORT ONLY: no --cov-fail-under until a floor is agreed
# (docs/process/branch-protection.md, "Coverage gate").
test-mariadb:
	@mkdir -p $(COV_DIR)
	@NON_RAG_MARIADB_REQUIRED=1 COVERAGE_FILE=$(COV_DIR)/.coverage "$(PY)" -m pytest -q \
		--cov=scr --cov=infrastructure --cov=tools --cov-branch \
		--cov-report=term:skip-covered \
		--cov-report=xml:$(COV_DIR)/coverage.xml \
		--cov-report=json:$(COV_DIR)/coverage.json \
		--cov-report=html:$(COV_DIR)/html

# Prints the single combined line+branch percentage of the last test-mariadb run.
coverage-total:
	@"$(PY)" -m coverage report --data-file=$(COV_DIR)/.coverage --format=total

acceptance-validate:
	@"$(PY)" tools/run_rag_acceptance.py --manifest $(ACCEPTANCE_MANIFEST) --output $(ACCEPTANCE_OUT)

# Runs the reviewed manifest's stages. Today only `contracts` runs
# (`python -m pytest -q`, the full suite without MariaDB); every GPU, paid,
# Raven and quality stage is `run: false` in the manifest. The stage command
# is a bare `python`, so activate .venv first when running this locally.
acceptance:
	@"$(PY)" tools/run_rag_acceptance.py --execute --manifest $(ACCEPTANCE_MANIFEST) --output $(ACCEPTANCE_OUT)

image:
	docker build --file infrastructure/raven_isolated/api.Dockerfile --tag $(IMAGE) .

# Offline import smoke: no network, read-only root. It also proves the image
# ships no ML runtime and no Modal SDK (CLAUDE.md §4: no torch, no weights),
# and that the image's own pillow meets the security floor (MVP-6.2a; the
# number is pinned to test/boundaries/test_dependency_security_floors.py).
# Its checks are asserts, so it first exits non-zero when Python would strip
# them (-O, or PYTHONOPTIMIZE set by the image or its base image).
image-smoke:
	docker run --rm --network none --read-only --tmpfs /tmp:rw,noexec,nosuid,size=64m \
		--entrypoint python $(IMAGE) -c \
		"import sys; sys.flags.optimize and sys.exit('image-smoke: python strips asserts here'); import importlib.util as u; import jinja2, lxml, prometheus_client, tokenizers, transformers; import scr.main; bad = [m for m in ('torch', 'modal', 'sentence_transformers', 'FlagEmbedding') if u.find_spec(m)]; assert not bad, bad; import PIL, PIL.Image, pptx; assert tuple(int(p) for p in PIL.__version__.split('.')[:3]) >= (12, 3, 0), PIL.__version__; print('offline_import_smoke_ok')"

# Same scanner, version and config as .github/workflows/secret-scan.yml.
# Redacted output; it reads committed history only, never the working tree.
secret-scan:
	$(GITLEAKS) git --no-banner --redact --config .github/gitleaks.toml \
		--gitleaks-ignore-path .github/.gitleaksignore .

# Static check of .github/workflows (decision ق-س: build and test only, never
# push or deploy). --selftest first plants every violation in a synthetic
# workflow and proves it is reported, so the real check cannot pass vacuously.
check-workflows:
	@"$(PY)" .github/scripts/check_workflows.py --selftest
	@"$(PY)" .github/scripts/check_workflows.py

# Every file a workflow or this Makefile names that git does not track. The
# commit series must include all of them, or the checks fail on checkout.
untracked-deps:
	@"$(PY)" .github/scripts/check_workflows.py --list-untracked

# What every PR must pass locally before review. The `mariadb`, `api-image`,
# `secret-scan` and `pr-title` CI checks need a database, Docker, gitleaks or
# a PR title, so they run separately: `make test-mariadb`, `make image
# image-smoke`, `make secret-scan` (CONTRIBUTING.md).
ci: lint check-workflows test

# Review exports may include uncommitted app changes; release exports default to
# HEAD and are generated by the tag workflow from its explicit source commit.
APP_EXPORT_OUT ?= .cache/app-repo
.PHONY: app-export app-export-verify test-release legacy-bench-enable legacy-bench-disable
app-export:
	"$(PY)" tools/release/export_app_repo.py --out "$(APP_EXPORT_OUT)"

app-export-verify:
	"$(PY)" tools/release/export_app_repo.py --verify --out "$(APP_EXPORT_OUT)"

test-release:
	"$(PY)" -m pytest test/tools/release test/tools/production/test_root_bridge_namespace.py test/tools/production/test_bridge_source_parity.py test/tools/production/test_press_root_discovery.py bridge/tests/test_distribution_manifest.py -q

legacy-bench-enable:
	"$(PY)" tools/release/legacy_bench.py --enable

legacy-bench-disable:
	"$(PY)" tools/release/legacy_bench.py --disable
