"""Architecture guard: no torch, no model weights, no model execution in the application.

The application is CPU-only and reaches models solely through the gateway URL
(CLAUDE.md §4, ADR 0002 §2).  The boundary ratchet cannot enforce that: it
walks first-party module edges only and is blind to ``import torch`` by
construction (CLAUDE.md §3.4).  This module is the third-party half of the same
walker -- ``iter_external_imports`` reuses ``_import_statements``, so an import
inside a function body or a nested class method is seen exactly as the ratchet
sees a first-party one.

The rule, stated precisely, because the obvious version is wrong here:

* **Application scope** is every module under ``scr/`` except ``scr/gpu_modal/**``,
  the separately deployed GPU layer.
* **Forbidden everywhere in scope**, at any depth and through a literal
  ``importlib.import_module``/``__import__``: the packages in
  ``FORBIDDEN_PACKAGES``.  There is no allowlist for them.
* **``transformers`` and ``tokenizers`` are shipped in the API image by reviewed
  decision** (``requirements-api.txt``: tokenizer/template code only, no torch,
  no weights), so they are not banned outright.  Each use must be an explicit
  ``(module path, package.Symbol)`` pair in ``TOKENIZER_ALLOWLIST``; a new use
  anywhere else fails.  A bare ``import transformers``, a star import and a
  dynamic import are refused even in an allowlisted module, because each
  exposes the model classes; and a model-class symbol (``AutoModel*``,
  ``*For<Task>``, ``*Model``, ``pipeline``) is refused even if someone adds it
  to the allowlist.
* **Transitively**: an application module may not load, through first-party
  imports, a module outside scope (i.e. under ``scr/gpu_modal/``) that imports a
  forbidden package at module level -- importing it would load the runtime.

What this guard cannot see, stated so nobody assumes it: attribute access on an
allowlisted import (``transformers_module.AutoModel`` after an allowed import),
a dynamic import whose target is not a string literal, and imports performed
*inside* a third-party package (for example ``langchain_community``'s
``UnstructuredFileLoader`` importing ``unstructured`` lazily).

Nothing here imports, executes or configures application code.
"""
from __future__ import annotations

import re
import shutil
from collections import defaultdict
from pathlib import Path

import pytest

from test.inventory.non_rag_inventory import (
    GENERATED_PATH_PARTS,
    PROJECT_ROOT,
    ExternalImport,
    dotted_module_for_path,
    iter_external_imports,
    iter_import_edges,
)

APPLICATION_PREFIX = "scr/"
GPU_LAYER_PREFIX = "scr/gpu_modal/"

#: Import roots that execute a model, load weights, or deploy GPU work.  No
#: allowlist exists for these; ``modal`` is here because an application module
#: that can build a Modal app can bill GPU seconds no ledger sees (CLAUDE.md §2.3).
FORBIDDEN_PACKAGES = frozenset({
    "torch",
    "torchvision",
    "torchaudio",
    "vllm",
    "sglang",
    "sentence_transformers",
    "FlagEmbedding",
    "modal",
    "flash_attn",
    "xformers",
    "accelerate",
    "bitsandbytes",
    "qwen_vl_utils",
    "onnxruntime",
    "tensorrt",
})

#: Shipped in the API image for exact tokenizer and chat-template budgeting only.
TOKENIZER_PACKAGES = frozenset({"transformers", "tokenizers"})

#: The only symbols an allowlist entry may ever name: tokenizer and config
#: objects, none of which loads weights or runs a model.
PERMITTED_TOKENIZER_SYMBOLS = frozenset({
    "tokenizers.Tokenizer",
    "transformers.PreTrainedTokenizerFast",
    "transformers.AutoTokenizer",
    "transformers.AutoConfig",
})

#: Every current tokenizer use, as (module path, package.Symbol).  A use
#: anywhere else fails; an entry that no longer matches an import also fails
#: (``test_the_scan_is_not_vacuous_and_the_allowlist_is_exact``).
TOKENIZER_ALLOWLIST = frozenset({
    # Exact MedMO chat-template prompt budgeting (``build_exact_medmo_tokenizer``).
    ("scr/stores/library/medmo_prompt_tokenizer.py", "tokenizers.Tokenizer"),
    ("scr/stores/library/medmo_prompt_tokenizer.py", "transformers.PreTrainedTokenizerFast"),
    # Pinned BGE tokenizer for semantic-chunk token budgets; hash-verified file, no weights.
    ("scr/stores/library/semantic_ingestion.py", "tokenizers.Tokenizer"),
})

#: Model classes and the inference entry point.  Refused even when allowlisted.
MODEL_EXECUTION_SYMBOL = re.compile(
    r"^(?:pipeline|\w*Pipeline|(?:TF|Flax)?AutoModel\w*|\w+For[A-Z]\w*|\w*Model)$"
)


def _in_application_scope(path: str) -> bool:
    return path.startswith(APPLICATION_PREFIX) and not path.startswith(GPU_LAYER_PREFIX)


def source_files(root: Path) -> list[Path]:
    """Every non-generated ``scr/**/*.py`` under ``root`` (GPU layer included,
    so first-party ``scr.gpu_modal`` targets resolve as first-party)."""

    return sorted(
        path for path in (root / "scr").rglob("*.py")
        if not any(part in f"/{path.relative_to(root).as_posix()}" for part in GENERATED_PATH_PARTS)
    )


def _imported_name(item: ExternalImport) -> str:
    return f"{item.module}.{item.symbol}" if item.symbol is not None else item.module


def _where(item: ExternalImport) -> str:
    depth = "dynamic import" if item.dynamic else "in function" if item.in_function else "module level"
    return f"{item.path}:{item.line} ({depth})"


def ml_runtime_violations(
    imports: list[ExternalImport],
    *,
    allowlist: frozenset[tuple[str, str]] = TOKENIZER_ALLOWLIST,
    forbidden: frozenset[str] = FORBIDDEN_PACKAGES,
) -> list[str]:
    """Return one message per application import that breaks the rule."""

    violations: list[str] = []
    for item in imports:
        if not _in_application_scope(item.path):
            continue
        name = _imported_name(item)
        if item.package in forbidden:
            violations.append(f"{_where(item)}: imports {name}, an ML runtime; call the model gateway instead")
        elif item.package in TOKENIZER_PACKAGES:
            if item.dynamic or item.symbol is None or item.symbol == "*":
                violations.append(f"{_where(item)}: {name} must be imported by explicit tokenizer symbol")
            elif MODEL_EXECUTION_SYMBOL.match(item.symbol):
                violations.append(f"{_where(item)}: imports model class {name}; no model execution in the application")
            elif (item.path, name) not in allowlist:
                violations.append(f"{_where(item)}: {name} is not allowlisted for this module")
    return violations


def transitive_runtime_loads(
    paths: list[Path],
    *,
    root: Path,
    forbidden: frozenset[str] = FORBIDDEN_PACKAGES,
) -> list[str]:
    """Application modules that load an out-of-scope module importing a runtime.

    From an application module every first-party edge is followed (function
    bodies included, because the application calls its own functions;
    ``TYPE_CHECKING`` excluded).  Once inside an out-of-scope module only its
    module-level edges are followed, plus the ancestor packages Python executes
    on the way, because that is exactly what importing it runs.  Out-of-scope
    modules are judged on their module-level imports only; in-scope modules
    are judged directly by ``ml_runtime_violations``.
    """

    relatives = [path.relative_to(root).as_posix() for path in paths]
    by_dotted = {dotted_module_for_path(relative): relative for relative in relatives}
    # Every edge of an application module may run (its functions are called);
    # an out-of-scope module only runs its module-level imports when loaded.
    any_edge: dict[str, set[str]] = defaultdict(set)
    module_level_edge: dict[str, set[str]] = defaultdict(set)
    for edge in iter_import_edges(paths, root=root, module_map={relative: "walked" for relative in relatives}):
        if not edge.in_type_checking:
            any_edge[edge.path].add(by_dotted[edge.target_dotted])
            if not edge.in_function:
                module_level_edge[edge.path].add(by_dotted[edge.target_dotted])
    loads_runtime: dict[str, list[str]] = defaultdict(list)
    for item in iter_external_imports(paths, root=root):
        if not item.in_function and not item.in_type_checking and (
            item.package in forbidden
            or (item.package == "transformers" and item.symbol and MODEL_EXECUTION_SYMBOL.match(item.symbol))
        ):
            loads_runtime[item.path].append(_imported_name(item))

    def with_ancestor_packages(relative: str) -> set[str]:
        found = {relative}
        parts = relative.split("/")[:-1]
        for depth in range(1, len(parts) + 1):
            package_init = "/".join([*parts[:depth], "__init__.py"])
            if package_init in relatives:
                found.add(package_init)
        return found

    findings: list[str] = []
    for start in relatives:
        if not _in_application_scope(start):
            continue
        seen, stack = {start}, [start]
        while stack:
            current = stack.pop()
            edges = any_edge if _in_application_scope(current) else module_level_edge
            for target in edges[current]:
                for loaded in with_ancestor_packages(target):
                    if loaded not in seen:
                        seen.add(loaded)
                        stack.append(loaded)
        for loaded in sorted(seen):
            if not _in_application_scope(loaded) and loads_runtime.get(loaded):
                findings.append(f"{start} loads {loaded}, which imports {sorted(loads_runtime[loaded])} at module level")
    return findings


def _scan(root: Path = PROJECT_ROOT) -> tuple[list[Path], list[ExternalImport]]:
    paths = source_files(root)
    return paths, iter_external_imports(paths, root=root)


# ---------------------------------------------------------------------------
# The guard, on the real tree.
# ---------------------------------------------------------------------------


def test_no_application_module_imports_an_ml_runtime() -> None:
    _, imports = _scan()
    assert ml_runtime_violations(imports) == []


def test_no_application_module_loads_an_ml_runtime_through_a_first_party_import() -> None:
    paths, _ = _scan()
    assert transitive_runtime_loads(paths, root=PROJECT_ROOT) == []


def test_the_scan_is_not_vacuous_and_the_allowlist_is_exact() -> None:
    paths, imports = _scan()
    in_scope = [path for path in paths if _in_application_scope(path.relative_to(PROJECT_ROOT).as_posix())]
    # Anti-vacuity: a refactor that points the scan at nothing, or loses a tree,
    # must fail loudly.  Measured 2026-10-11, after M3.1 deleted
    # scr/routes/{nlp,schemes/nlp}.py: 153 files in scope (155 before it), of
    # which scr/DB 39, scr/integrations 32, scr/stores/library 27,
    # scr/routes 12, scr/stores/documents 9, top-level modules 8,
    # scr/stores/embeddings 7, and 19 more in trees of 1-4 files.  The floor
    # was derived on 2026-10-06 as 144 - 7 + 1 = 138 (144 in scope then).
    # Files added since have widened the margin to 15, so today losing a whole
    # 7-file tree (scr/stores/embeddings) would NOT trip it; every larger tree
    # still would.  The same derivation on today's count gives 153 - 7 + 1 =
    # 147; raising the floor is a reviewed change, not part of a deletion pass.
    # A deletion lowers it deliberately, with a new measurement here -- never
    # by rounding down to a loose number (100 would have let all of
    # scr/integrations vanish unnoticed).
    assert len(in_scope) >= 138, len(in_scope)
    assert any(item.package == "sqlalchemy" for item in imports if _in_application_scope(item.path))
    # The GPU layer is walked (so first-party targets resolve) and really does
    # import runtimes -- proving the scope filter, not an empty scan, passes it.
    assert any(item.package in FORBIDDEN_PACKAGES for item in imports if item.path.startswith(GPU_LAYER_PREFIX))
    observed = {
        (item.path, _imported_name(item))
        for item in imports
        if _in_application_scope(item.path) and item.package in TOKENIZER_PACKAGES
    }
    # Set equality, not a subset: a stale entry is a silent future exemption.
    assert observed == TOKENIZER_ALLOWLIST


def test_the_allowlist_names_only_tokenizer_and_config_objects() -> None:
    for path, name in sorted(TOKENIZER_ALLOWLIST):
        assert _in_application_scope(path) and (PROJECT_ROOT / path).is_file(), path
        assert name in PERMITTED_TOKENIZER_SYMBOLS, name
        assert not MODEL_EXECUTION_SYMBOL.match(name.rsplit(".", 1)[1]), name
    assert not FORBIDDEN_PACKAGES & TOKENIZER_PACKAGES


@pytest.mark.parametrize(
    "symbol",
    ["AutoModel", "AutoModelForCausalLM", "Qwen3VLForConditionalGeneration", "LlamaModel",
     "PreTrainedModel", "pipeline", "TextGenerationPipeline", "TFAutoModel"],
)
def test_model_classes_are_recognised(symbol: str) -> None:
    assert MODEL_EXECUTION_SYMBOL.match(symbol)


@pytest.mark.parametrize("symbol", ["PreTrainedTokenizerFast", "AutoTokenizer", "AutoConfig", "Tokenizer"])
def test_tokenizer_and_config_objects_are_not_model_classes(symbol: str) -> None:
    assert not MODEL_EXECUTION_SYMBOL.match(symbol)


# ---------------------------------------------------------------------------
# Mutation check: plant violations in a scratch copy of real application files.
# ---------------------------------------------------------------------------

#: Real files copied verbatim into the scratch tree; plants are appended.
_SCRATCH_SOURCES = (
    "scr/stores/library/worker.py",
    "scr/stores/library/medmo_prompt_tokenizer.py",
    "scr/stores/library/semantic_ingestion.py",
    "scr/gpu_modal/bge_m3_hybrid_inference/model_provenance.py",
)
_NON_ALLOWLISTED = "scr/stores/library/worker.py"
_ALLOWLISTED = "scr/stores/library/medmo_prompt_tokenizer.py"
_GPU_LAYER = "scr/gpu_modal/bge_m3_hybrid_inference/model_provenance.py"


def _scratch_violations(tmp_path: Path, *, target: str, plant: str) -> list[str]:
    for relative in _SCRATCH_SOURCES:
        destination = tmp_path / relative
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(PROJECT_ROOT / relative, destination)
    planted = tmp_path / target
    planted.write_text(planted.read_text(encoding="utf-8") + "\n\n" + plant, encoding="utf-8")
    paths = source_files(tmp_path)
    return ml_runtime_violations(iter_external_imports(paths, root=tmp_path))


_FAILING_PLANTS = {
    "torch_at_module_level": (_NON_ALLOWLISTED, "import torch\n", "module level"),
    "torch_inside_a_function": (_NON_ALLOWLISTED, "def _planted():\n    import torch\n", "in function"),
    "torch_inside_a_nested_class_method": (
        _NON_ALLOWLISTED,
        "class _Outer:\n    class _Inner:\n        def method(self):\n            import torch\n",
        "in function",
    ),
    "from_torch_inside_an_allowlisted_module": (_ALLOWLISTED, "def _planted():\n    from torch import nn\n", "in function"),
    "torch_through_import_module": (
        _NON_ALLOWLISTED, "def _planted():\n    import importlib\n    importlib.import_module('torch')\n", "dynamic import",
    ),
    "sentence_transformers_in_a_lazy_property": (
        _NON_ALLOWLISTED,
        "class _Lazy:\n    @property\n    def model(self):\n        from sentence_transformers import SentenceTransformer\n",
        "in function",
    ),
    "modal_at_module_level": (_NON_ALLOWLISTED, "import modal\n", "module level"),
    "model_class_in_an_allowlisted_module": (
        _ALLOWLISTED, "def _planted():\n    from transformers import AutoModelForCausalLM\n", "in function",
    ),
    "bare_transformers_in_an_allowlisted_module": (_ALLOWLISTED, "import transformers\n", "module level"),
    "allowed_tokenizer_in_a_non_allowlisted_module": (
        _NON_ALLOWLISTED, "def _planted():\n    from transformers import PreTrainedTokenizerFast\n", "in function",
    ),
}


@pytest.mark.parametrize("case", sorted(_FAILING_PLANTS))
def test_a_planted_violation_fails_the_guard(tmp_path: Path, case: str) -> None:
    target, plant, depth = _FAILING_PLANTS[case]
    violations = _scratch_violations(tmp_path, target=target, plant=plant)
    assert len(violations) == 1, violations
    assert violations[0].startswith(f"{target}:") and f"({depth})" in violations[0], violations


@pytest.mark.parametrize(
    ("target", "plant"),
    [
        # The allowlisted pair, planted again in its allowlisted module.
        (_ALLOWLISTED, "def _planted():\n    from transformers import PreTrainedTokenizerFast\n"),
        # The GPU layer is out of application scope by design.
        (_GPU_LAYER, "import torch\ndef _planted():\n    from transformers import AutoModelForCausalLM\n"),
    ],
)
def test_a_permitted_plant_passes_the_guard(tmp_path: Path, target: str, plant: str) -> None:
    violations = _scratch_violations(tmp_path, target=target, plant=plant)
    assert violations == []


def test_the_scratch_copy_itself_is_clean(tmp_path: Path) -> None:
    """The mutation baseline: the copied files pass before anything is planted."""

    violations = _scratch_violations(tmp_path, target=_NON_ALLOWLISTED, plant="")
    assert violations == []


def test_an_application_module_loading_a_gpu_module_that_imports_torch_fails(tmp_path: Path) -> None:
    for relative, source in {
        "scr/__init__.py": "",
        "scr/gpu_modal/__init__.py": "",
        "scr/gpu_modal/runtime_app.py": "import torch\n",
        "scr/gpu_modal/package_with_runtime/__init__.py": "import modal\n",
        "scr/gpu_modal/package_with_runtime/contract.py": "LIMIT = 1\n",
        "scr/gpu_modal/clean.py": "def run():\n    import torch\n",
        "scr/stores/direct.py": "def handler():\n    from scr.gpu_modal import runtime_app\n",
        "scr/stores/through_package.py": "from scr.gpu_modal.package_with_runtime.contract import LIMIT\n",
        "scr/stores/only_lazy.py": "from scr.gpu_modal.clean import run\n",
    }.items():
        (tmp_path / relative).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / relative).write_text(source, encoding="utf-8")
    findings = transitive_runtime_loads(source_files(tmp_path), root=tmp_path)
    assert [finding.split(" loads ")[0] for finding in findings] == [
        "scr/stores/direct.py",
        "scr/stores/through_package.py",
    ]
