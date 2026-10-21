"""Offline manifest plan and university-account-only generation deployment.

``python -m scr.gpu_modal.prepare2 plan --json`` prints the reviewed parameters.
Production defaults to min1/max4/buffer0; min0 serving requires a versioned
cold-start approval. BGE and reranker are local, never prepared or deployed by this command.
"""

from __future__ import annotations

import argparse
import ast
import difflib
import hashlib
import importlib.metadata
import inspect
import json
import os
import platform
import re
import shutil
import subprocess
import sys
import tempfile
import time
from dataclasses import asdict, dataclass, replace
from pathlib import Path, PurePosixPath
from typing import Any, Callable, Mapping, Sequence
from urllib.parse import urlparse

from scr.gpu_modal.manifest import DEFAULT_MANIFEST, DeploymentManifest, load_manifest
from scr.gpu_modal.prepare2_coldstart import record as record_coldstart
from scr.gpu_modal.query_path_inference.deployment import server_options
from scr.gpu_modal.query_path_inference.image_build import (
    CONTEXT_ENV,
    DOCKERFILE_ENV,
    PIN_FIELDS,
    image_pins,
    stage_context,
)

from . import account_names as ACCOUNT
from .bge_m3_hybrid_inference import model_provenance as hybrid_provenance
from .bge_reranker_v2_m3_inference import model_provenance as reranker_provenance
from .query_path_inference.config import _ENV_PREFIX as QUERY_ENV_PREFIX
from .query_path_inference.config import QueryPathSettings
from .query_path_inference.runtime import default_query_model_paths
from .shared.model_files import validate_model_artifacts, verify_model_content

GPU_MODAL_ROOT = Path(__file__).resolve().parent
REPOSITORY_ROOT = GPU_MODAL_ROOT.parents[1]
LIVE_DEPLOYMENT = GPU_MODAL_ROOT / "query_path_inference" / "deployment.py"
GATEWAY_CONFIG = GPU_MODAL_ROOT / "gateway" / "config.py"
GATEWAY_APP = GPU_MODAL_ROOT / "gateway" / "app.py"
MEDMO_CONTENT_MANIFEST_NAME = "medmo_content_manifest.json"

ACCOUNT_TABLE = Path(ACCOUNT.__file__).resolve()

#: Runtime wiring belongs outside the checkout. Operators mount these files
#: explicitly into the gateway. The first holds URLs only; the second holds
#: the proxy token only. Both are mode 0600.
GENERATED_DIRECTORY = Path(os.environ.get('XDG_STATE_HOME', Path.home() / '.local/state')) / 'makka-ai/modal'
ENDPOINTS_FILE = GENERATED_DIRECTORY / ".modal-endpoints.runtime.env"
PROXY_TOKEN_FILE = GENERATED_DIRECTORY / ".modal-proxy-token.runtime.env"
RUNTIME_COST_TOOL = REPOSITORY_ROOT / "tools" / "check_modal_runtime_cost.py"
START_COMMAND = "./infrastructure/raven_isolated/api-start.sh up -d"

PREPARE2_APP_NAME = ACCOUNT.PREPARE2_APP
MANIFEST_SUFFIX = ACCOUNT.PREPARE2_MANIFEST_SUFFIX
VOLUME_MOUNT_ROOT = "/volumes"  # inside prepare2's own container only
MANIFEST_SCHEMA = "raven-prepare2-artifact/2"
HF_CACHE_DIRECTORY = ".cache"

KIND_SNAPSHOT = "snapshot"
KIND_MEDMO_MIRROR = "medmo-mirror"
KIND_MEDMO_REQUANTIZE = "medmo-requantize"
MEDMO_SOURCES = ("mirror", "requantize")

#: Each serving package with a ``model_provenance.py`` validates a provenance
#: file at startup; preparation writes it with the same module, for the
#: packages of deployed apps only.
PROVENANCE_MODULES = {
    "bge_m3_hybrid_inference": hybrid_provenance,
    "bge_reranker_v2_m3_inference": reranker_provenance,
}

# --- capacity and cost ---------------------------------------------------
# Downloads need no GPU; only re-quantization and the load check do.  L4 is the
# GPU every current serving app and the current MedMO preparation use.
PREPARE_CPU_CORES = 1.0
PREPARE_MEMORY_MIB = 2_048
PREPARE_TIMEOUT_SECONDS = 2 * 60 * 60
QUANTIZE_GPU = QueryPathSettings.model_fields["modal_gpu"].default
QUANTIZE_CPU_CORES = 4.0
QUANTIZE_MEMORY_MIB = 32_768
QUANTIZE_TIMEOUT_SECONDS = 2 * 60 * 60
VERIFY_LOAD_LAUNCH_MARGIN_SECONDS = 600
CLI_TIMEOUT_SECONDS = 60
DEPLOY_TIMEOUT_SECONDS = 60 * 60
RUNTIME_CHECK_TIMEOUT_SECONDS = 180
DEFAULT_MAX_GPU_USD = 30.0
#: Idle seconds before the live app's last container scales to zero (user
#: decision 2026-10-11).  ``QueryPathSettings.scaledown_window_seconds``
#: (query_path_inference/config.py) is the setting; ``RAG_QUERY_`` its prefix.
LIVE_SCALEDOWN_WINDOW_SECONDS = 300

# Public Modal prices checked 2026-10-04 -- docs/modal-warm-floor-tradeoff.md:29-32
# and docs/implementation/unified-rag-plan.md:296 (https://modal.com/pricing).
# Arithmetic, not a bill; region multipliers, image builds and storage are not covered.
COST_SOURCE = "docs/modal-warm-floor-tradeoff.md:29-32; docs/implementation/unified-rag-plan.md:296 (modal.com/pricing, checked 2026-10-04)"
L4_USD_PER_SECOND = 0.000222
CPU_USD_PER_CORE_SECOND = 0.0000131
RAM_USD_PER_GIB_SECOND = 0.00000222

# Verification imports deployment -> snapshot_runtime -> generation_http.
# Keep that import graph available on CPU without installing the GPU engine.
DOWNLOAD_PACKAGES = ("huggingface-hub>=0.27", "pydantic>=2,<3", "httpx>=0.28,<1", "fastapi>=0.115,<1", "uvicorn>=0.30,<1", "pillow>=12.3.0,<13")
QUANTIZE_PACKAGES = ("torch", "torchvision", "transformers", "llmcompressor", "accelerate", "pillow")
RECORDED_TOOLS = (
    "huggingface-hub", "pydantic", "torch", "transformers", "llmcompressor", "compressed-tensors", "accelerate",
)

#: The current text-only 8-bit method, read off the pinned checkpoint's
#: ``config.json`` ``quantization_config`` (compressed-tensors, llm-compressor
#: ``FP8_DYNAMIC``): FP8 E4M3 weights per output channel, FP8 activations per
#: token computed at run time, Linear layers only, and every vision Linear plus
#: ``lm_head`` left BF16.
TEXT_ONLY_FP8_RECIPE: dict[str, Any] = {
    "quant_method": "compressed-tensors",
    "format": "float-quantized",
    "scheme": "FP8_DYNAMIC",
    "targets": ["Linear"],
    "weights": {"num_bits": 8, "type": "float", "strategy": "channel", "symmetric": True, "dynamic": False},
    "input_activations": {"num_bits": 8, "type": "float", "strategy": "token", "symmetric": True, "dynamic": True},
    "kept_bf16": ["lm_head", "model.visual.*"],
}
VISION_MODULE_PREFIX = "model.visual."
TEXT_LAYER_PREFIX = "model.language_model.layers."
_VISION_BLOCK_LINEARS = ("attn.qkv", "attn.proj", "mlp.linear_fc1", "mlp.linear_fc2")
_VISION_MERGER_LINEARS = ("linear_fc1", "linear_fc2")
_TEXT_LAYER_LINEARS = (
    "self_attn.q_proj", "self_attn.k_proj", "self_attn.v_proj", "self_attn.o_proj",
    "mlp.gate_proj", "mlp.up_proj", "mlp.down_proj",
)

#: Proxy token shapes (``modal workspace proxy-tokens --help``: ``wk-`` / ``ws-``).
PROXY_TOKEN_ID_PATTERN = re.compile(r"\Awk-[A-Za-z0-9_-]{1,128}\Z")
PROXY_TOKEN_SECRET_PATTERN = re.compile(r"\Aws-[A-Za-z0-9_-]{1,256}\Z")

EXIT_OK = 0
EXIT_FAILED = 1
EXIT_REFUSED = 2

#: ``run`` refuses before any Modal call unless this is True.  It is the
#: release switch for this tool: set True only when the whole test suite for
#: prepare2 passes on the final code.
PREPARE2_READY = True


class PlanError(RuntimeError):
    """The serving code disagrees with itself; nothing may be prepared."""


class Refused(RuntimeError):
    """A real run was refused before anything was created."""


# --- reading names from the serving code ---------------------------------

def _parse(path: Path) -> ast.Module:
    return ast.parse(path.read_text(encoding="utf-8"), filename=str(path))


def _module_constants(tree: ast.Module) -> dict[str, str]:
    constants: dict[str, str] = {}
    for node in tree.body:
        if isinstance(node, ast.Assign) and isinstance(node.value, ast.Constant) and isinstance(node.value.value, str):
            for target in node.targets:
                if isinstance(target, ast.Name):
                    constants[target.id] = node.value.value
    return constants


def _resolve_string(node: ast.AST, constants: Mapping[str, str]) -> str | None:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.Name):
        return constants.get(node.id)
    if isinstance(node, ast.JoinedStr):
        parts: list[str] = []
        for value in node.values:
            inner = value.value if isinstance(value, ast.FormattedValue) else value
            resolved = _resolve_string(inner, constants)
            if resolved is None:
                return None
            parts.append(resolved)
        return "".join(parts)
    return None


def _is_modal_call(node: ast.AST, *attributes: str) -> bool:
    """True for ``modal.<a>(...)`` or ``modal.<a>.<b>(...)``."""

    if not isinstance(node, ast.Call):
        return False
    current: ast.AST = node.func
    for attribute in reversed(attributes):
        if not isinstance(current, ast.Attribute) or current.attr != attribute:
            return False
        current = current.value
    return isinstance(current, ast.Name) and current.id == "modal"


@dataclass(frozen=True)
class ModalDeclarations:
    """What one source file declares to Modal, by variable name."""

    apps: dict[str, str]
    volumes: dict[str, str]
    mounts: dict[str, str]
    secrets: frozenset[str]
    constants: dict[str, str]
    lines: dict[str, int]
    server_classes: dict[str, str]  # app variable -> class decorated with ``<app>.server(...)``


def read_modal_declarations(path: Path) -> ModalDeclarations:
    tree = _parse(path)
    constants = _module_constants(tree)
    apps: dict[str, str] = {}
    volumes: dict[str, str] = {}
    mounts: dict[str, str] = {}
    secrets: set[str] = set()
    lines: dict[str, int] = {}
    server_classes: dict[str, str] = {}
    for node in tree.body:
        if isinstance(node, ast.Assign) and isinstance(node.targets[0], ast.Name):
            lines.setdefault(f"constant:{node.targets[0].id}", node.lineno)
        if isinstance(node, ast.ClassDef):
            for decorator in node.decorator_list:
                target = decorator.func if isinstance(decorator, ast.Call) else decorator
                if isinstance(target, ast.Attribute) and target.attr == "server" and isinstance(target.value, ast.Name):
                    server_classes[target.value.id] = node.name
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
            variable = node.targets[0].id
            if _is_modal_call(node.value, "App") and node.value.args:
                name = _resolve_string(node.value.args[0], constants)
                if name is not None:  # a serving file without a literal app fails in discovery
                    apps[variable] = name
                    lines.setdefault(name, node.lineno)
            elif _is_modal_call(node.value, "Volume", "from_name") and node.value.args:
                name = _resolve_string(node.value.args[0], constants)
                if name is not None:
                    volumes[variable] = name
                    lines.setdefault(name, node.lineno)
        if _is_modal_call(node, "Secret", "from_name") and node.args:
            name = _resolve_string(node.args[0], constants)
            if name is not None:
                secrets.add(name)
                lines.setdefault(name, node.lineno)
        volume_maps: list[ast.Dict] = []
        if isinstance(node, ast.keyword) and node.arg == "volumes" and isinstance(node.value, ast.Dict):
            volume_maps.append(node.value)
        if isinstance(node, ast.Dict):
            for key, value in zip(node.keys, node.values, strict=True):
                if isinstance(key, ast.Constant) and key.value == "volumes" and isinstance(value, ast.Dict):
                    volume_maps.append(value)
        for mapping in volume_maps:
            for key, value in zip(mapping.keys, mapping.values, strict=True):
                mount = _resolve_string(key, constants) if key is not None else None
                if mount is None or not isinstance(value, ast.Name):
                    continue
                if mounts.get(mount, value.id) != value.id:
                    raise PlanError(f"{path}: {mount} is mounted from two different volumes")
                mounts[mount] = value.id
    return ModalDeclarations(apps, volumes, mounts, frozenset(secrets), constants, lines, server_classes)


@dataclass(frozen=True)
class ServingApp:
    app_name: str
    module: str
    source: str
    package: str
    volumes: tuple[tuple[str, str], ...]  # (volume name, mount point)
    live: bool
    env_prefix: str
    model_path: str | None
    auxiliary_apps: tuple[str, ...] = ()
    diagnostic_function: str | None = None
    model_path_line: int | None = None
    server_class: str | None = None

    @property
    def deploy_command(self) -> list[str]:
        return [sys.executable, "-m", "modal", "deploy", "-m", self.module + "::app"]


@dataclass(frozen=True)
class AccountNames:
    serving_apps: tuple[ServingApp, ...]
    preparation_apps: tuple[tuple[str, str], ...]  # (app name, module) superseded by prepare2
    volumes: tuple[str, ...]
    secrets: tuple[str, ...]
    where: dict[str, str]  # name -> "path:line" where the code declares it

    @property
    def live_app(self) -> ServingApp:
        (live,) = [app for app in self.serving_apps if app.live]
        return live

    @property
    def deployable_app_names(self) -> frozenset[str]:
        return frozenset(app.app_name for app in self.serving_apps)

    @property
    def auxiliary_app_names(self) -> frozenset[str]:
        return frozenset(name for app in self.serving_apps for name in app.auxiliary_apps)

    def app(self, name: str) -> ServingApp:
        (found,) = [app for app in self.serving_apps if app.app_name == name]
        return found

    @property
    def deployed_apps(self) -> tuple[ServingApp, ...]:
        """The apps ``run`` deploys: declared by the code and not excluded; live first."""

        chosen = [app for app in self.serving_apps if app.app_name not in ACCOUNT.INTENTIONALLY_NOT_RECREATED]
        return tuple(sorted(chosen, key=lambda item: (not item.live, item.app_name)))


def _dotted(path: Path, root: Path = GPU_MODAL_ROOT) -> str:
    return ".".join(path.relative_to(root.parents[1]).with_suffix("").parts)


def _diagnostic_function(path: Path, auxiliary_variables: set[str]) -> str | None:
    for node in _parse(path).body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            for decorator in node.decorator_list:
                target = decorator.func if isinstance(decorator, ast.Call) else decorator
                if (
                    isinstance(target, ast.Attribute) and target.attr == "function"
                    and isinstance(target.value, ast.Name) and target.value.id in auxiliary_variables
                ):
                    return node.name
    return None


def serving_sources(root: Path = GPU_MODAL_ROOT) -> list[Path]:
    return sorted(root.glob("*/modal_app.py")) + sorted(root.glob("*/deployment.py"))


def discover_account_names(root: Path = GPU_MODAL_ROOT) -> AccountNames:
    manifest = load_manifest()
    source = str(LIVE_DEPLOYMENT.relative_to(REPOSITORY_ROOT))
    live = ServingApp(app_name=manifest.app_name, module='scr.gpu_modal.query_path_inference.deployment',
                      source=source, package='query_path_inference', volumes=(('medmo-model', '/weights/medmo'),),
                      live=True, env_prefix=QUERY_ENV_PREFIX, model_path='/weights/medmo/MedMO-8B-FP8',
                      server_class=manifest.server_class)
    for path in serving_sources(root):
        if path != LIVE_DEPLOYMENT:
            raise PlanError('legacy Modal retrieval deployments are refused')
    return AccountNames((live,), (), ('medmo-model',), (), {manifest.app_name: source})


def gateway_account_variables(path: Path = GATEWAY_CONFIG) -> tuple[str, ...]:
    """Gateway env names whose values come from the Modal account."""

    names: set[str] = set()
    for node in ast.walk(_parse(path)):
        if (
            isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "getenv"
            and node.args and isinstance(node.args[0], ast.Constant) and isinstance(node.args[0].value, str)
        ):
            name = node.args[0].value
            if name.endswith("_SERVER_URL") or name.startswith("MODAL_"):
                names.add(name)
    return tuple(sorted(names))


NAMES = discover_account_names()


# --- the text-only quantization contract ----------------------------------

def vision_linear_modules(config: Mapping[str, Any]) -> list[str]:
    vision = config["vision_config"]
    depth = int(vision["depth"])
    deepstack = len(vision.get("deepstack_visual_indexes") or ())
    names = [f"{VISION_MODULE_PREFIX}blocks.{index}.{leaf}" for index in range(depth) for leaf in _VISION_BLOCK_LINEARS]
    names += [f"{VISION_MODULE_PREFIX}merger.{leaf}" for leaf in _VISION_MERGER_LINEARS]
    names += [
        f"{VISION_MODULE_PREFIX}deepstack_merger_list.{index}.{leaf}"
        for index in range(deepstack) for leaf in _VISION_MERGER_LINEARS
    ]
    return names


def text_linear_modules(config: Mapping[str, Any]) -> list[str]:
    layers = int(config["text_config"]["num_hidden_layers"])
    return [f"{TEXT_LAYER_PREFIX}{index}.{leaf}" for index in range(layers) for leaf in _TEXT_LAYER_LINEARS]


def _ignored_by(ignore: Sequence[str]) -> Callable[[str], bool]:
    patterns = [re.compile(entry[3:]) for entry in ignore if entry.startswith("re:")]
    exact = {entry for entry in ignore if not entry.startswith("re:")}
    return lambda name: name in exact or any(pattern.fullmatch(name) for pattern in patterns)


def check_text_only_quantization(config: Mapping[str, Any]) -> dict[str, Any]:
    """Prove a checkpoint config quantizes text Linear layers only, as today.

    Raises ``ValueError`` unless: the method is compressed-tensors; every
    config group targets Linear with the recipe's 8-bit float weights and
    per-token dynamic activations; every vision Linear (tower blocks, merger,
    deepstack mergers) and ``lm_head`` is ignored; no text decoder Linear is
    ignored; and nothing outside vision and ``lm_head`` is ignored.
    """

    recipe = TEXT_ONLY_FP8_RECIPE
    quantization = config.get("quantization_config")
    if not isinstance(quantization, dict):
        raise ValueError("checkpoint has no quantization_config")
    if quantization.get("quant_method") != recipe["quant_method"]:
        raise ValueError(f"quant_method must be {recipe['quant_method']}")
    groups = quantization.get("config_groups")
    if not isinstance(groups, dict) or not groups:
        raise ValueError("quantization_config has no config_groups")
    for group_name, group in groups.items():
        if group.get("targets") != recipe["targets"]:
            raise ValueError(f"{group_name} must target exactly {recipe['targets']}")
        for part in ("weights", "input_activations"):
            observed = group.get(part) or {}
            for key, expected in recipe[part].items():
                if observed.get(key) != expected:
                    raise ValueError(f"{group_name}.{part}.{key} is {observed.get(key)!r}, expected {expected!r}")
    ignore = quantization.get("ignore")
    if not isinstance(ignore, list) or not all(isinstance(entry, str) for entry in ignore):
        raise ValueError("quantization_config.ignore must be a list of module names")
    ignored = _ignored_by(ignore)
    vision = vision_linear_modules(config)
    text = text_linear_modules(config)
    missing_vision = [name for name in vision if not ignored(name)]
    if missing_vision:
        raise ValueError(f"vision modules would be quantized: {missing_vision[:3]}")
    if not ignored("lm_head"):
        raise ValueError("lm_head would be quantized")
    ignored_text = [name for name in text if ignored(name)]
    if ignored_text:
        raise ValueError(f"text modules would stay unquantized: {ignored_text[:3]}")
    stray = [
        entry for entry in ignore
        if not entry.startswith("re:") and entry != "lm_head" and not entry.startswith(VISION_MODULE_PREFIX)
    ]
    if stray:
        raise ValueError(f"unexpected unquantized modules: {stray[:3]}")
    return {
        "quantized": f"{len(text)} text decoder Linear layers, FP8 E4M3 (weights per channel, activations per token, dynamic)",
        "kept_bf16": f"{len(vision)} vision Linear layers (tower, merger, deepstack mergers) and lm_head",
        "quantized_text_linear_modules": len(text),
        "bf16_vision_linear_modules": len(vision),
    }


def requantize_modifier_arguments(config: Mapping[str, Any]) -> dict[str, Any]:
    """llm-compressor ``QuantizationModifier`` arguments for the current recipe."""

    return {
        "targets": list(TEXT_ONLY_FP8_RECIPE["targets"]),
        "scheme": TEXT_ONLY_FP8_RECIPE["scheme"],
        "ignore": ["lm_head", *vision_linear_modules(config)],
    }


# --- the plan ---------------------------------------------------------------

@dataclass(frozen=True)
class ArtifactSpec:
    key: str
    volume: str
    path: str
    repository: str
    revision: str
    kind: str
    consumers: tuple[str, ...]
    provenance_package: str | None = None
    revision_metadata_file: str | None = None
    expected_bytes: int | None = None
    content_manifest: str | None = None
    content_manifest_sha256: str | None = None
    recipe: dict[str, Any] | None = None
    base_repository: str | None = None
    base_revision: str | None = None
    base_path: str | None = None
    expected_files: tuple[str, ...] | None = None
    code_sources: tuple[str, ...] = ()
    allow_patterns: tuple[str, ...] | None = None
    ignore_patterns: tuple[str, ...] | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _locate(path: str | Path, bindings: Sequence[tuple[str, str]]) -> tuple[str, str]:
    target = PurePosixPath(str(path))
    for volume, mount in bindings:
        mount_path = PurePosixPath(mount)
        if target != mount_path and target.is_relative_to(mount_path):
            return volume, str(target.relative_to(mount_path))
    raise PlanError(f"{target} is not inside any mounted volume")


def _read_json(path: Path) -> dict[str, Any]:
    value = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict):
        raise PlanError(f"{path} is not a JSON object")
    return value


def build_artifacts(names: AccountNames = NAMES, *, medmo_source: str = "mirror") -> tuple[ArtifactSpec, ...]:
    """Exactly the folders the deployed apps read; excluded apps contribute nothing."""

    if medmo_source not in MEDMO_SOURCES:
        raise PlanError(f"medmo source must be one of {MEDMO_SOURCES}")
    live = names.live_app
    paths = default_query_model_paths()
    medmo_manifest_path = paths.contract_manifest.with_name(MEDMO_CONTENT_MANIFEST_NAME)
    medmo_manifest_bytes = medmo_manifest_path.read_bytes()
    medmo = json.loads(medmo_manifest_bytes)
    entries: dict[tuple[str, str], dict[str, Any]] = {}

    runtime_source = f"{Path(inspect.getsourcefile(default_query_model_paths)).relative_to(REPOSITORY_ROOT)}:{inspect.getsourcelines(default_query_model_paths)[1]}"

    def add(volume: str, relative: str, consumer: str, repository: str, revision: str, *, source: str, **extra: Any) -> None:
        entry = entries.setdefault((volume, relative), {"repository": repository, "revision": revision, "consumers": [], "sources": []})
        entry["sources"].append(source)
        if (entry["repository"], entry["revision"]) != (repository, revision):
            raise PlanError(f"{volume}:{relative} is pinned to two models: {entry['repository']}@{entry['revision']} and {repository}@{revision}")
        for key, value in extra.items():
            if value is None:
                continue
            if entry.get(key) not in (None, value):
                raise PlanError(f"{volume}:{relative} has conflicting {key}")
            entry[key] = value
        entry["consumers"].append(consumer)

    medmo_volume, medmo_relative = _locate(paths.medmo_model, live.volumes)
    add(medmo_volume, medmo_relative, f"{live.app_name}:{paths.medmo_model}", medmo["repository"], medmo["revision"],
        source=runtime_source, medmo=True)
    for app in names.deployed_apps:
        if app.live:
            continue
        if not app.model_path:
            raise PlanError(f"{app.source} declares no MODEL_PATH")
        volume, relative = _locate(app.model_path, app.volumes)
        consumer = f"{app.app_name}:{app.model_path}"
        source = f"{app.source}:{app.model_path_line}"
        provenance = PROVENANCE_MODULES.get(app.package)
        if provenance is not None:
            add(volume, relative, consumer, provenance.REPOSITORY, provenance.MODEL_REVISION, source=source,
                provenance_package=app.package)
        elif (volume, relative) in entries:
            entries[(volume, relative)]["consumers"].append(consumer)
            entries[(volume, relative)]["sources"].append(source)
        else:
            raise PlanError(f"{app.source} reads {app.model_path}, which nothing pins to a revision")

    specs: list[ArtifactSpec] = []
    for (volume, relative), entry in entries.items():
        key = PurePosixPath(relative).name
        common = dict(key=key, volume=volume, path=relative, consumers=tuple(entry["consumers"]),
                      code_sources=tuple(entry["sources"]), expected_files=ACCOUNT.VOLUME_FILES.get((volume, relative)),
                      provenance_package=entry.get("provenance_package"),
                      revision_metadata_file=entry.get("revision_metadata_file"))
        if entry.get("medmo") and medmo_source == "mirror":
            specs.append(ArtifactSpec(
                repository=entry["repository"], revision=entry["revision"], kind=KIND_MEDMO_MIRROR,
                expected_bytes=sum(int(item["size"]) for item in medmo["expected_files"].values()),
                content_manifest=medmo_manifest_bytes.decode("utf-8"),
                content_manifest_sha256=hashlib.sha256(medmo_manifest_bytes).hexdigest(),
                recipe=TEXT_ONLY_FP8_RECIPE, allow_patterns=tuple(sorted(medmo["expected_files"])), **common,
            ))
        elif entry.get("medmo"):
            (base_repository,) = medmo["base_model_publisher_claim"]
            base_revision = medmo["current_base_catalog_metadata"][base_repository]["sha"]
            specs.append(ArtifactSpec(
                repository=base_repository, revision=base_revision, kind=KIND_MEDMO_REQUANTIZE,
                recipe=TEXT_ONLY_FP8_RECIPE, base_repository=base_repository, base_revision=base_revision,
                base_path=str(PurePosixPath("models") / PurePosixPath(base_repository).name), **common,
            ))
        else:
            specs.append(ArtifactSpec(repository=entry["repository"], revision=entry["revision"], kind=KIND_SNAPSHOT,
                                      ignore_patterns=tuple(ACCOUNT.SNAPSHOT_IGNORE_PATTERNS), **common))
    return tuple(specs)


def _table_citation(name: str) -> str:
    """``account_names.py:<line>`` of the first line that spells ``name`` exactly."""

    needle = f'"{name}"'
    for number, line in enumerate(ACCOUNT_TABLE.read_text(encoding="utf-8").splitlines(), start=1):
        if needle in line and not line.lstrip().startswith("#"):
            return f"{ACCOUNT_TABLE.relative_to(REPOSITORY_ROOT)}:{number}"
    return str(ACCOUNT_TABLE.relative_to(REPOSITORY_ROOT))


def _spelling_key(name: str) -> str:
    return re.sub(r"[\s_\-/.]", "", name.lower())


def _compare(kind: str, table: Sequence[str], code: Sequence[str], code_where: Callable[[str], str]) -> list[str]:
    """Each disagreement once, with both spellings; never resolved here."""

    only_table = sorted(set(table) - set(code))
    only_code = sorted(set(code) - set(table))
    problems: list[str] = []
    for name in only_table:
        twins = [other for other in only_code if _spelling_key(other) == _spelling_key(name)]
        if twins:
            only_code.remove(twins[0])
            problems.append(f"{kind}: spelling differs -- table {name!r} ({_table_citation(name)}) vs code {twins[0]!r} ({code_where(twins[0])})")
        else:
            problems.append(f"{kind}: table has {name!r} ({_table_citation(name)}); the code declares no such name")
    for name in only_code:
        problems.append(f"{kind}: code declares {name!r} ({code_where(name)}); the table does not")
    return problems


def _serves_route(app: ServingApp, route: str) -> bool:
    server = GPU_MODAL_ROOT / app.package / "http_server.py"
    return server.is_file() and f'@app.post("{route}")' in server.read_text(encoding="utf-8")


def endpoint_mismatches(names: AccountNames = NAMES) -> list[str]:
    """Each gateway upstream variable is mapped to a deployed app that serves its route."""

    gateway_where = lambda _name: f"{GATEWAY_CONFIG.relative_to(REPOSITORY_ROOT)} os.getenv"  # noqa: E731
    variables = set(gateway_account_variables())
    problems = _compare("gateway upstream variable", sorted(ACCOUNT.ENDPOINT_VARIABLES),
                        sorted(variables - {ACCOUNT.PROXY_TOKEN_VARIABLE}), gateway_where)
    if ACCOUNT.PROXY_TOKEN_VARIABLE not in variables:
        problems.append(f"gateway: {ACCOUNT.PROXY_TOKEN_VARIABLE!r} ({_table_citation(ACCOUNT.PROXY_TOKEN_VARIABLE)}) is not read by {GATEWAY_CONFIG.name}")
    if set(ACCOUNT.ENDPOINT_ROUTES) != set(ACCOUNT.ENDPOINT_VARIABLES):
        problems.append(f"table: ENDPOINT_ROUTES and ENDPOINT_VARIABLES name different variables ({_table_citation('MEDMO_SERVER_URL')})")
    deployed = {app.app_name: app for app in names.deployed_apps}
    gateway_source = GATEWAY_APP.read_text(encoding="utf-8")
    for variable, app_name in sorted(ACCOUNT.ENDPOINT_VARIABLES.items()):
        route = ACCOUNT.ENDPOINT_ROUTES.get(variable, "")
        app = deployed.get(app_name)
        if app is None:
            problems.append(f"endpoint: {variable} points at {app_name!r}, which run does not deploy")
            continue
        if not app.server_class:
            problems.append(f"endpoint: {app.source} declares no `@app.server` class to resolve a URL from")
        if not _serves_route(app, route):
            problems.append(f"endpoint: {variable} -> {app_name} does not serve {route} ({app.package}/http_server.py)")
        if f'+ "{route}"' not in gateway_source:
            problems.append(f"endpoint: the gateway does not relay {route} ({GATEWAY_APP.relative_to(REPOSITORY_ROOT)})")
    unused = sorted(set(deployed) - set(ACCOUNT.ENDPOINT_VARIABLES.values()))
    problems += [f"serving app: {name!r} is deployed but no gateway variable points at it" for name in unused]
    return problems


def account_mismatches(names: AccountNames = NAMES, artifacts: Sequence[ArtifactSpec] | None = None) -> list[str]:
    manifest = load_manifest()
    problems = []
    if tuple(app.app_name for app in names.deployed_apps) != (manifest.app_name,):
        problems.append('only manifest generation app may deploy')
    if any(spec.key in {'bge-m3', 'bge-reranker-v2-m3'} for spec in (artifacts or build_artifacts(names))):
        problems.append('retrieval artifacts must remain local')
    return problems


# --- scale-to-zero, enforced at deploy time --------------------------------

def scale_to_zero_overrides(app: ServingApp) -> dict[str, str]:
    """Compatibility name: no longer forces a scale-to-zero deployment."""
    if not app.live or app.app_name != load_manifest().app_name:
        raise Refused('legacy Modal retrieval deployment refused')
    return {}


def deploy_environment(app: ServingApp, base: Mapping[str, str]) -> dict[str, str]:
    scale_to_zero_overrides(app)
    return dict(base)


def scale_to_zero_proof(app: ServingApp, environment: Mapping[str, str], *, bootstrap: bool = False) -> dict[str, Any]:
    """Prove the selected manifest profile, including refusal of legacy min0."""
    try:
        scale_to_zero_overrides(app)
        settings = QueryPathSettings.from_env(environment)
        options = server_options(settings, bootstrap=bootstrap)
    except ValueError as error:
        raise Refused(str(error)) from None
    return {**options, 'scaledown_window_seconds': settings.scaledown_window_seconds,
            'startup_timeout_seconds': settings.startup_timeout_seconds,
            'request_timeout_seconds': settings.request_timeout_seconds,
            'allow_scale_to_zero': False}


# --- cost ---------------------------------------------------------------------

def _usd(seconds: float, *, gpu: bool, cpu: float | None = None, memory_mib: int | None = None) -> float:
    rate = (L4_USD_PER_SECOND if gpu else 0.0)
    if cpu is not None:
        rate += cpu * CPU_USD_PER_CORE_SECOND
    if memory_mib is not None:
        rate += memory_mib / 1024 * RAM_USD_PER_GIB_SECOND
    return round(seconds * rate, 4)


def cost_estimate(names: AccountNames, artifacts: Sequence[ArtifactSpec], proofs: Mapping[str, Mapping[str, Any]], *,
                  verify_load: bool) -> dict[str, Any]:
    """Upper bounds from timeouts and sourced rates.  Arithmetic, not a bill."""

    live = proofs[names.live_app.app_name]
    gpu_items: list[dict[str, Any]] = [
        {"item": f"deploy {app.app_name} with the manifest warm floor (continuous cost; not bounded by preparation estimate)", "gpu_seconds_max": 0}
        for app in names.deployed_apps
    ]
    if any(spec.kind == KIND_MEDMO_REQUANTIZE for spec in artifacts):
        gpu_items.append({"item": f"requantize MedMO on one {QUANTIZE_GPU} (timeout)", "gpu_seconds_max": QUANTIZE_TIMEOUT_SECONDS})
    if verify_load:
        gpu_items.append({"item": f"verify-load diagnostic on one {live['gpu']} (startup + request timeout)",
                          "gpu_seconds_max": live["startup_timeout_seconds"] + live["request_timeout_seconds"]})
    gpu_seconds = sum(item["gpu_seconds_max"] for item in gpu_items)
    downloads = [spec for spec in artifacts if spec.kind != KIND_MEDMO_REQUANTIZE]
    cpu_ram = len(downloads) * _usd(PREPARE_TIMEOUT_SECONDS, gpu=False, cpu=PREPARE_CPU_CORES, memory_mib=PREPARE_MEMORY_MIB)
    if any(spec.kind == KIND_MEDMO_REQUANTIZE for spec in artifacts):
        cpu_ram += _usd(QUANTIZE_TIMEOUT_SECONDS, gpu=False, cpu=QUANTIZE_CPU_CORES, memory_mib=QUANTIZE_MEMORY_MIB)
    per_wake = {
        app.app_name: _usd(proofs[app.app_name]["startup_timeout_seconds"] + proofs[app.app_name]["scaledown_window_seconds"]
                           + proofs[app.app_name].get("request_timeout_seconds", 0), gpu=True)
        for app in names.deployed_apps
    }
    return {
        "source": COST_SOURCE,
        "gpu_items": gpu_items,
        "gpu_seconds_max": gpu_seconds,
        "gpu_usd_max": round(gpu_seconds * L4_USD_PER_SECOND, 4),
        "cpu_ram_usd_max": round(cpu_ram, 4),
        "not_covered": "image builds, Volume storage, region multipliers",
        "project_use_gpu_usd_per_cold_wake_max": per_wake,
        "warm_floor": "production reserves one L4 continuously; see manifest profile",
    }


def _settings_or_error(factory: Callable[[], Any]) -> tuple[Any | None, str | None]:
    # ``Refused`` and ``PlanError`` are RuntimeErrors: caught here so a deploy-proof refusal is reported inside the
    # plan as a line, never a traceback.  A ``PlanError`` from ``build_artifacts`` (a non-live app with no pinned
    # MODEL_PATH) comes before any plan exists; `main` reports that one as a single REFUSED line.
    try:
        return factory(), None
    except (ValueError, Refused, PlanError) as error:
        return None, f"{type(error).__name__}: {error}"


def deploy_proofs(names: AccountNames, base_environment: Mapping[str, str], *, bootstrap: bool = False) -> dict[str, dict[str, Any]]:
    return {app.app_name: scale_to_zero_proof(app, deploy_environment(app, base_environment), bootstrap=bootstrap)
            for app in names.deployed_apps}


def build_plan(names: AccountNames = NAMES, *, medmo_source: str = "mirror", verify_load: bool = False,
               environ: Mapping[str, str] | None = None) -> dict[str, Any]:
    """Everything a run would do, read only from local files."""

    environ = os.environ if environ is None else environ
    artifacts = build_artifacts(names, medmo_source=medmo_source)
    mismatches = account_mismatches(names, build_artifacts(names))
    proofs, proof_error = _settings_or_error(lambda: deploy_proofs(names, environ))
    if proof_error is None and proofs is None:
        proof_error = "no proof"
    deploy = [
        {"app": app.app_name, "module": app.module, "server_class": app.server_class, "live": app.live,
         "volumes": [{"volume": volume, "mount": mount} for volume, mount in app.volumes],
         "forced_env": scale_to_zero_overrides(app),
         "settings_with_forced_env": (proofs or {}).get(app.app_name),
         "gateway_variables": sorted(name for name, target in ACCOUNT.ENDPOINT_VARIABLES.items() if target == app.app_name)}
        for app in names.deployed_apps
    ]
    not_recreated = [
        {"app": app.app_name, "source": names.where.get(app.app_name, app.source),
         "reason": ACCOUNT.INTENTIONALLY_NOT_RECREATED[app.app_name]}
        for app in names.serving_apps if app.app_name in ACCOUNT.INTENTIONALLY_NOT_RECREATED
    ]
    medmo_manifest_sha256 = next((spec.content_manifest_sha256 for spec in artifacts if spec.content_manifest_sha256), None)
    live = names.live_app
    return {
        "contacts_modal": False,
        "account": "the active Modal credentials at run time (shown, never stored)",
        "account_table": {"module": str(ACCOUNT_TABLE.relative_to(REPOSITORY_ROOT)), "source": ACCOUNT.TABLE_SOURCE},
        "mismatches": mismatches,
        "prepare2_app": {"name": PREPARE2_APP_NAME, "ephemeral": True, "deployed": False},
        "volumes": [{"name": name, "created_if_missing": True, "mount_in_prepare2": volume_mount(name)} for name in ACCOUNT.VOLUMES],
        "modal_secrets_expected": list(ACCOUNT.SECRETS),
        "unserved_paths_not_recreated": [
            {"volume": volume, "path": path, "reason": reason}
            for volume, paths in sorted(ACCOUNT.UNSERVED_PATHS.items()) for path, reason in sorted(paths.items())
        ],
        "files_prepare2_adds": [f"{spec.volume}:{spec.path}{MANIFEST_SUFFIX}" for spec in artifacts],
        "artifacts": [
            {
                "key": spec.key, "volume": spec.volume, "path": spec.path, "kind": spec.kind,
                "repository": spec.repository, "revision": spec.revision,
                "size_bytes": spec.expected_bytes if spec.expected_bytes is not None else "UNKNOWN (plan never contacts Hugging Face)",
                "consumers": list(spec.consumers), "writes_provenance_file": spec.provenance_package is not None,
                "required_files": list(spec.expected_files) if spec.expected_files else "UNKNOWN until downloaded",
                "allow_patterns": list(spec.allow_patterns) if spec.allow_patterns else None,
                "ignore_patterns": list(spec.ignore_patterns) if spec.ignore_patterns else None,
                "manifest": f"{spec.volume}:{spec.path}{MANIFEST_SUFFIX}",
            }
            for spec in artifacts
        ],
        "deploy": deploy,
        "deploy_settings_error": proof_error,
        "intentionally_not_recreated": not_recreated,
        "auxiliary_apps": sorted(names.auxiliary_app_names),
        "superseded_preparation_apps": [{"app": name, "module": module} for name, module in names.preparation_apps],
        "generated_files": {
            "endpoints": {"path": str(ENDPOINTS_FILE), "mode": "0600",
                          "variables": sorted(ACCOUNT.ENDPOINT_VARIABLES), "holds": "URLs only"},
            "proxy_token": {"path": str(PROXY_TOKEN_FILE), "mode": "0600",
                            "variables": [ACCOUNT.PROXY_TOKEN_VARIABLE],
                            "holds": "the gateway proxy token; created only when the existing one is not on the active account; never printed"},
            "loaded_by": "explicit external runtime mounts selected by the operator",
        },
        "medmo_content_manifest_sha256": medmo_manifest_sha256,
        "functions": {
            "prepare_artifact": {"gpu": None, "cpu": PREPARE_CPU_CORES, "memory_mib": PREPARE_MEMORY_MIB,
                                 "timeout_seconds": PREPARE_TIMEOUT_SECONDS, "max_containers": 1},
            "requantize_artifact": {"gpu": QUANTIZE_GPU, "cpu": QUANTIZE_CPU_CORES, "memory_mib": QUANTIZE_MEMORY_MIB,
                                    "timeout_seconds": QUANTIZE_TIMEOUT_SECONDS, "max_containers": 1,
                                    "used": medmo_source == "requantize"},
            "verify_load": {"enabled": verify_load,
                            "command": " ".join(verify_load_command(names)[2:]),
                            "timeout_seconds": (proofs[live.app_name]["startup_timeout_seconds"] + proofs[live.app_name]["request_timeout_seconds"]) if proofs else None},
        },
        "cost": cost_estimate(names, artifacts, proofs, verify_load=verify_load) if proofs else None,
        "next_command": START_COMMAND,
    }


def verify_load_command(names: AccountNames = NAMES) -> list[str]:
    live = names.live_app
    if not live.diagnostic_function:
        raise PlanError(f"{live.source} declares no diagnostic function")
    return [sys.executable, "-m", "modal", "run", "-m", f"{live.module}::{live.diagnostic_function}"]


def render_cost(cost: Mapping[str, Any] | None) -> list[str]:
    if not cost:
        return ["Cost: UNKNOWN (deploy settings did not parse)"]
    lines = [f"Cost bounds (USD, {cost['source']}; arithmetic, not a bill):"]
    lines += [f"  GPU <= {round(item['gpu_seconds_max'] * L4_USD_PER_SECOND, 4)}  {item['item']}" for item in cost["gpu_items"]]
    lines.append(f"  GPU total <= {cost['gpu_usd_max']}   CPU/RAM total <= {cost['cpu_ram_usd_max']}   not covered: {cost['not_covered']}")
    lines.append("  later, per cold wake while the project is used (start + request + idle tail): "
                 + ", ".join(f"{app} <= {usd}" for app, usd in cost["project_use_gpu_usd_per_cold_wake_max"].items()))
    lines.append(f"  warm floor: {cost['warm_floor']}")
    return lines


def render_plan(plan: Mapping[str, Any]) -> str:
    lines = ["prepare2 plan -- read from local files only; Modal and Hugging Face were not contacted.", ""]
    table = plan["account_table"]
    lines.append(f"Account: {plan['account']}. Name table: {table['module']} ({table['source']})")
    if plan["mismatches"]:
        lines.append(f"MISMATCHES between the name table and the serving code ({len(plan['mismatches'])}); `run` refuses until they are resolved:")
        lines += [f"  - {problem}" for problem in plan["mismatches"]]
    else:
        lines.append("Name table and serving code agree exactly.")
    lines.append("")
    lines.append(f"1. Volumes (created if missing): {', '.join(item['name'] for item in plan['volumes'])}"
                 f"  -- via the ephemeral app {plan['prepare2_app']['name']} (never deployed)")
    for item in plan["artifacts"]:
        lines.append(f"   {item['volume']}:{item['path']}  <- {item['repository']}@{item['revision']}  [{item['kind']}]")
        lines.append(f"       read by: {', '.join(item['consumers'])}; size: {item['size_bytes']}")
        patterns = (f"only {len(item['allow_patterns'])} pinned files" if item["allow_patterns"]
                    else f"skips {', '.join(item['ignore_patterns'])}" if item["ignore_patterns"] else "whole snapshot")
        lines.append(f"       download: {patterns}; manifest: {item['manifest']}"
                     + ("; writes the serving provenance file" if item["writes_provenance_file"] else ""))
    lines.append("")
    lines.append("2. Deploy (manifest profile enforced):")
    if plan["deploy_settings_error"]:
        lines.append(f"   REFUSED at run time: {plan['deploy_settings_error']}")
    for item in plan["deploy"]:
        forced = " ".join(f"{key}={value}" for key, value in item["forced_env"].items())
        proof = item["settings_with_forced_env"] or {}
        lines.append(f"   {item['app']} ({item['module']}::{item['server_class']}) for {', '.join(item['gateway_variables'])}")
        lines.append(f"       {forced}  -> min_containers={proof.get('min_containers')}, buffer={proof.get('buffer_containers')}, "
                     f"max={proof.get('max_containers')}, idle scale-down {proof.get('scaledown_window_seconds')} s")
    for item in plan["intentionally_not_recreated"]:
        lines.append(f"   not deployed: {item['app']} ({item['source']}) -- {item['reason']}")
    for item in plan["unserved_paths_not_recreated"]:
        lines.append(f"   not prepared: {item['volume']}:{item['path']} -- {item['reason']}")
    lines.append("")
    generated = plan["generated_files"]
    lines.append(f"3. Endpoint URLs resolved from Modal -> {generated['endpoints']['path']} (mode 0600, URLs only: "
                 f"{', '.join(generated['endpoints']['variables'])})")
    lines.append(f"4. {generated['proxy_token']['variables'][0]} -> {generated['proxy_token']['path']} (mode 0600, never printed; "
                 "created with the Modal SDK only when the stored one is not on the active account)")
    lines.append(f"   Both are loaded by {generated['loaded_by']}.")
    lines.append("5. tools/check_modal_runtime_cost.py, then the start command: " + plan["next_command"])
    lines.append("")
    verify = plan["functions"]["verify_load"]
    lines.append(f"verify-load: {'ON' if verify['enabled'] else 'off'} -> {verify['command']}, timeout {verify['timeout_seconds']} s")
    if plan["superseded_preparation_apps"]:
        lines.append("Superseded (do not run on the new account): "
                     + ", ".join(item["module"] for item in plan["superseded_preparation_apps"]))
    if plan["medmo_content_manifest_sha256"]:
        lines.append(f"Optional serving content check: RAG_QUERY_VERIFY_MEDMO_CONTENT=true RAG_QUERY_MEDMO_CONTENT_MANIFEST_SHA256={plan['medmo_content_manifest_sha256']}")
    lines.append("")
    lines += render_cost(plan["cost"])
    return "\n".join(lines)


# --- preparing one artifact (runs inside the container; pure enough to test) ---

def manifest_path(volume_root: Path, relative: str) -> Path:
    target = volume_root / relative
    return target.with_name(target.name + MANIFEST_SUFFIX)


def artifact_identity(spec: Mapping[str, Any]) -> dict[str, Any]:
    identity = {key: spec.get(key) for key in (
        "key", "volume", "path", "repository", "revision", "kind", "recipe",
        "provenance_package", "base_repository", "base_revision", "allow_patterns", "ignore_patterns",
    )}
    return json.loads(json.dumps(identity))  # tuples and lists compare equal after a JSON round trip


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while block := handle.read(4 * 1024 * 1024):
            digest.update(block)
    return digest.hexdigest()


def hash_tree(directory: Path) -> dict[str, dict[str, Any]]:
    """Every regular file under ``directory``, except Hugging Face's own cache."""

    files: dict[str, dict[str, Any]] = {}
    for path in sorted(directory.rglob("*")):
        relative = path.relative_to(directory)
        if relative.parts[0] == HF_CACHE_DIRECTORY or path.is_symlink() or not path.is_file():
            continue
        files[relative.as_posix()] = {"size": path.stat().st_size, "sha256": _sha256_file(path)}
    return files


def provenance_payload(package: str) -> str:
    module = PROVENANCE_MODULES[package]
    return json.dumps({"repository": module.REPOSITORY, "revision": module.MODEL_REVISION}, separators=(",", ":"))


def check_serving_postconditions(spec: Mapping[str, Any], target: Path, *, clock: Callable[[], float] = time.monotonic) -> dict[str, Any]:
    """The checks the serving code itself runs on this directory at startup."""

    validate_model_artifacts(target)
    result: dict[str, Any] = {}
    if spec.get("expected_files"):
        present = {entry.name for entry in target.iterdir()}
        missing = [name for name in spec["expected_files"] if name not in present]
        if missing:
            raise RuntimeError(f"{spec['key']}: files the account table requires are missing (exact names): {missing[:5]}")
        result["required_files_present"] = len(spec["expected_files"])
    if spec.get("revision_metadata_file"):
        lines = (target / spec["revision_metadata_file"]).read_text(encoding="utf-8").splitlines()
        if not lines or lines[0].strip() != spec["revision"]:
            raise RuntimeError(f"{spec['key']}: download metadata does not record {spec['revision']}")
    if spec.get("provenance_package"):
        PROVENANCE_MODULES[spec["provenance_package"]].validate_pinned_model_provenance(target)
    if spec["kind"] == KIND_MEDMO_MIRROR:
        with tempfile.TemporaryDirectory(prefix="prepare2-") as scratch:
            pinned = Path(scratch) / MEDMO_CONTENT_MANIFEST_NAME
            pinned.write_bytes(spec["content_manifest"].encode("utf-8"))
            result["content_receipt"] = verify_model_content(
                target, pinned, expected_sha256=spec["content_manifest_sha256"],
                deadline=clock() + PREPARE_TIMEOUT_SECONDS / 2, clock=clock,
            )
    if spec["kind"] in (KIND_MEDMO_MIRROR, KIND_MEDMO_REQUANTIZE):
        result["quantization"] = check_text_only_quantization(json.loads((target / "config.json").read_text(encoding="utf-8")))
    return result


def artifact_status(spec: Mapping[str, Any], volume_root: Path) -> tuple[bool, str]:
    target = volume_root / spec["path"]
    if not target.is_dir():
        return False, "absent"
    try:
        recorded = json.loads(manifest_path(volume_root, spec["path"]).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False, "no readable prepare2 manifest"
    if recorded.get("schema") != MANIFEST_SCHEMA or recorded.get("identity") != artifact_identity(spec):
        return False, "manifest identity differs"
    files = recorded.get("files")
    if not isinstance(files, dict) or not files:
        return False, "manifest lists no files"
    for name, expected in files.items():
        path = target / name
        if not path.is_file() or path.stat().st_size != expected.get("size") or _sha256_file(path) != expected.get("sha256"):
            return False, f"checksum differs: {name}"
    try:
        check_serving_postconditions(spec, target)
    except (OSError, ValueError, RuntimeError) as error:
        return False, f"serving check fails: {error}"
    return True, "manifest, revision and checksums match"


def _tool_versions() -> dict[str, str]:
    versions = {"python": platform.python_version()}
    for package in RECORDED_TOOLS:
        try:
            versions[package] = importlib.metadata.version(package)
        except importlib.metadata.PackageNotFoundError:
            versions[package] = "not-installed"
    return versions


def _write_manifest(spec: Mapping[str, Any], volume_root: Path, checks: Mapping[str, Any]) -> dict[str, Any]:
    target = volume_root / spec["path"]
    files = hash_tree(target)
    manifest = {
        "schema": MANIFEST_SCHEMA,
        "identity": artifact_identity(spec),
        "files": files,
        "total_bytes": sum(item["size"] for item in files.values()),
        "serving_checks": {key: value for key, value in checks.items()},
        "tools": _tool_versions(),
        "prepare2_source_sha256": _sha256_file(Path(__file__)),
        "prepared_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }
    path = manifest_path(volume_root, spec["path"])
    staging = path.with_name(path.name + ".tmp")
    staging.write_text(json.dumps(manifest, indent=2, sort_keys=True), encoding="utf-8")
    os.replace(staging, path)
    return manifest


def prepare_artifact_at(
    spec: Mapping[str, Any],
    volume_root: Path,
    *,
    force: bool = False,
    download: Callable[[str, str, Path], None],
    quantize: Callable[[Mapping[str, Any], Path], None] | None = None,
) -> dict[str, Any]:
    target = volume_root / spec["path"]
    summary = {"key": spec["key"], "volume": spec["volume"], "path": spec["path"]}
    if not force:
        current, reason = artifact_status(spec, volume_root)
        if current:
            return {**summary, "status": "skipped", "reason": reason}
        if spec["kind"] == KIND_MEDMO_MIRROR and target.is_dir():
            # A byte-identical copy (for example one copied from another
            # account) passes the pinned content check without a download.
            try:
                checks = check_serving_postconditions(spec, target)
            except (OSError, ValueError, RuntimeError):
                pass
            else:
                manifest = _write_manifest(spec, volume_root, checks)
                return {**summary, "status": "adopted", "reason": "matches the pinned content manifest", "bytes": manifest["total_bytes"]}
    manifest_path(volume_root, spec["path"]).unlink(missing_ok=True)
    if force and target.exists():
        shutil.rmtree(target)
    if spec["kind"] == KIND_MEDMO_REQUANTIZE:
        if quantize is None:
            raise RuntimeError("re-quantization needs the GPU function")
        quantize(spec, volume_root)
    else:
        target.parent.mkdir(parents=True, exist_ok=True)
        download(spec["repository"], spec["revision"], target)
    if spec.get("provenance_package"):
        (target / PROVENANCE_MODULES[spec["provenance_package"]].PROVENANCE_FILE).write_text(
            provenance_payload(spec["provenance_package"]), encoding="utf-8",
        )
    checks = check_serving_postconditions(spec, target)
    manifest = _write_manifest(spec, volume_root, checks)
    return {**summary, "status": "prepared", "bytes": manifest["total_bytes"], "files": len(manifest["files"])}


def _hf_download(repository: str, revision: str, local_dir: Path, *,
                 allow_patterns: Sequence[str] | None = None, ignore_patterns: Sequence[str] | None = None) -> None:
    from huggingface_hub import snapshot_download  # noqa: PLC0415 - deployment-only dependency

    snapshot_download(repo_id=repository, revision=revision, local_dir=str(local_dir),
                      allow_patterns=list(allow_patterns) if allow_patterns else None,
                      ignore_patterns=list(ignore_patterns) if ignore_patterns else None)


def downloader_for(spec: Mapping[str, Any]) -> Callable[[str, str, Path], None]:
    """The Hugging Face download restricted to what the serving code reads."""

    def download(repository: str, revision: str, local_dir: Path) -> None:
        _hf_download(repository, revision, local_dir,
                     allow_patterns=spec.get("allow_patterns"), ignore_patterns=spec.get("ignore_patterns"))
    return download


def _requantize_medmo(spec: Mapping[str, Any], volume_root: Path) -> None:
    """Re-apply the current text-only FP8 recipe to the pinned base model."""

    import torch  # noqa: PLC0415 - preparation-only dependencies; offline planning stays light
    from huggingface_hub import snapshot_download  # noqa: PLC0415
    from llmcompressor import oneshot  # noqa: PLC0415
    from llmcompressor.modifiers.quantization import QuantizationModifier  # noqa: PLC0415
    from transformers import AutoProcessor, Qwen3VLForConditionalGeneration  # noqa: PLC0415

    source = volume_root / spec["base_path"]
    target = volume_root / spec["path"]
    snapshot_download(repo_id=spec["base_repository"], revision=spec["base_revision"], local_dir=str(source))
    config = json.loads((source / "config.json").read_text(encoding="utf-8"))
    model = Qwen3VLForConditionalGeneration.from_pretrained(
        source, dtype=torch.bfloat16, device_map="auto", low_cpu_mem_usage=True, local_files_only=True,
    )
    oneshot(model=model, recipe=QuantizationModifier(**requantize_modifier_arguments(config)))
    if target.exists():
        shutil.rmtree(target)
    model.save_pretrained(target, save_compressed=True)
    AutoProcessor.from_pretrained(source, local_files_only=True).save_pretrained(target)


# --- Modal ------------------------------------------------------------------

def volume_mount(name: str) -> str:
    return f"{VOLUME_MOUNT_ROOT}/{name}"


# --- generated files (local; never the user's .env or existing *.runtime.env) ---

def validate_endpoint_url(variable: str, url: object) -> str:
    """The gateway's own rule (gateway/config.py:298-305): a base HTTPS URL."""

    if not isinstance(url, str) or not url.strip():
        raise RuntimeError(f"{variable}: Modal returned no URL")
    value = url.strip().rstrip("/")
    parsed = urlparse(value)
    if (parsed.scheme != "https" or not parsed.netloc or parsed.username or parsed.password
            or parsed.query or parsed.fragment or parsed.path not in ("",) or any(ch.isspace() for ch in value)):
        raise RuntimeError(f"{variable}: Modal returned something that is not a base HTTPS URL")
    return value


def _write_private_file(path: Path, text: str) -> None:
    """Atomic write, mode 0600 from the first byte."""

    path.parent.mkdir(parents=True, exist_ok=True)
    staging = path.with_name(f"{path.name}.tmp-{os.getpid()}")
    descriptor = os.open(staging, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(staging, path)
    finally:
        if staging.exists():
            staging.unlink()
    os.chmod(path, 0o600)


def render_endpoints_file(urls: Mapping[str, str]) -> str:
    if set(urls) != set(ACCOUNT.ENDPOINT_VARIABLES):
        raise RuntimeError("the endpoint file must hold exactly the gateway upstream variables")
    header = ("# Generated by `python -m scr.gpu_modal.prepare2 run`. URLs only; rewritten on every run.\n"
              "# Mount this external runtime wiring explicitly into the gateway.\n")
    return header + "".join(f"{name}={validate_endpoint_url(name, urls[name])}\n" for name in sorted(urls))


def pin_bootstrap_url(path: Path, before: str, manifest: DeploymentManifest, url: str, out: Any) -> None:
    """Pin only SDK metadata, preserving other approval fields and comments."""
    replace(manifest, modal_url=url).require_ready()
    if path.read_text() != before or load_manifest(path) != manifest:
        raise ValueError('deployment manifest changed during bootstrap; refusing to overwrite it')
    after, count = re.subn(r'^modal_url\s*=\s*.*$', 'modal_url = ' + json.dumps(url), before, flags=re.M)
    if count != 1:
        raise ValueError('bootstrap requires exactly one modal_url assignment')
    _say(out, ''.join(difflib.unified_diff(before.splitlines(keepends=True), after.splitlines(keepends=True),
                                        fromfile=str(path), tofile=str(path))))
    _write_private_file(path, after)
    # Modal preserves mount permission bits. This policy contains no secrets;
    # keep it readable by the image's UID 10001 after the atomic replacement.
    os.chmod(path, 0o644)
    _say(out, 'Pinned SDK-resolved modal_url; review and commit the manifest diff before enabling traffic.')


def stored_proxy_token_id(path: Path = PROXY_TOKEN_FILE) -> str | None:
    """The token *id* in prepare2's own token file; the secret is never returned."""

    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return None
    for line in text.splitlines():
        name, separator, value = line.partition("=")
        if separator and name.strip() == ACCOUNT.PROXY_TOKEN_VARIABLE:
            token_id = value.strip().split(".", 1)[0]
            return token_id if PROXY_TOKEN_ID_PATTERN.fullmatch(token_id) else None
    return None


def write_proxy_token_file(token_id: str, token_secret: str, path: Path = PROXY_TOKEN_FILE) -> None:
    if not PROXY_TOKEN_ID_PATTERN.fullmatch(token_id or "") or not PROXY_TOKEN_SECRET_PATTERN.fullmatch(token_secret or ""):
        raise RuntimeError("Modal returned a proxy token in an unexpected format; nothing was written")
    _write_private_file(path, (
        "# Generated by `python -m scr.gpu_modal.prepare2 run`. Secret: mode 0600, never commit, never print.\n"
        f"{ACCOUNT.PROXY_TOKEN_VARIABLE}={token_id}.{token_secret}\n"
    ))


# --- the operations that contact Modal (injected in tests) -------------------

@dataclass
class Operations:
    identity: Callable[[], dict[str, Any]]
    prepare: Callable[[Sequence[ArtifactSpec], bool], list[dict[str, Any]]]
    deploy: Callable[[ServingApp, Mapping[str, str]], int]
    server_url: Callable[[str, str], str | None]
    proxy_tokens: Callable[[], dict[str, bool]]  # token id -> scoped to environments
    create_proxy_token: Callable[[str], tuple[str, str]]
    verify_load: Callable[[Sequence[str], Mapping[str, str], int], int]
    runtime_check: Callable[[], int]
    image_info: Callable[[str, str], dict[str, str]] | None = None


def _real_identity() -> dict[str, Any]:
    import modal  # noqa: PLC0415 - offline planning must not require the SDK

    workspace = modal.Workspace.from_context()
    workspace.hydrate()
    try:
        completed = subprocess.run([sys.executable, "-m", "modal", "profile", "current"], capture_output=True, text=True,
                                   timeout=CLI_TIMEOUT_SECONDS, check=False, cwd=REPOSITORY_ROOT)
        profile = completed.stdout.strip() if completed.returncode == 0 else None
    except (OSError, subprocess.TimeoutExpired):
        profile = None
    from_environment = bool(os.environ.get("MODAL_TOKEN_ID"))
    return {"workspace": workspace.name, "profile": None if from_environment else profile,
            "credentials": "MODAL_TOKEN_ID/MODAL_TOKEN_SECRET environment variables" if from_environment else "the active Modal profile",
            "environment": os.environ.get("MODAL_ENVIRONMENT") or "the profile's / workspace's default"}


#: Set only by ``_real_prepare`` for the duration of a run: a private copy of
#: ``scr/gpu_modal`` that the preparation images bake in (``copy=True``), so an
#: edit to the working tree during a run cannot change or abort the build.
SOURCE_SNAPSHOT: Path | None = None
SNAPSHOT_IGNORE = ("__pycache__", "*.pyc", ".DS_Store")


def take_source_snapshot(destination: Path) -> tuple[Path, str]:
    """Copy ``scr/gpu_modal`` to ``destination/scr/gpu_modal``; return the root and a content digest."""

    target = destination / "scr" / "gpu_modal"
    shutil.copytree(GPU_MODAL_ROOT, target, ignore=shutil.ignore_patterns(*SNAPSHOT_IGNORE))
    digest = hashlib.sha256()
    for path in sorted(target.rglob("*")):
        if path.is_file():
            digest.update(path.relative_to(destination).as_posix().encode() + b"\0" + path.read_bytes())
    return destination, digest.hexdigest()


def with_source_snapshot(image: Any) -> Any:
    """The image plus the snapshot at ``/root/scr``; refuses outside a run."""

    if SOURCE_SNAPSHOT is None:
        raise RuntimeError("the preparation images are built only by `prepare2 run`, from a source snapshot")
    return (image.add_local_dir(SOURCE_SNAPSHOT / "scr", remote_path="/root/scr", copy=True)
            .add_local_file(Path(os.environ.get('ASSISTANT_MODAL_MANIFEST', REPOSITORY_ROOT / 'infrastructure/modal/manifest.toml')),
                            '/root/infrastructure/modal/manifest.toml', copy=True))


def _real_prepare(specs: Sequence[ArtifactSpec], force: bool) -> list[dict[str, Any]]:
    """Run the selected preparations in ephemeral apps built from a source snapshot.

    Only the work selected builds an image: downloads run in
    ``prepare2_modal.app`` (CPU, huggingface-hub + pydantic); the
    torch/llm-compressor image belongs to ``prepare2_modal.requantize_app``,
    which is entered only for ``--medmo-source requantize``.
    """

    global SOURCE_SNAPSHOT
    if not PREPARE2_READY:  # defence in depth: main() already refused
        raise Refused("prepare2 is not released (PREPARE2_READY is False)")
    downloads = [spec for spec in specs if spec.kind != KIND_MEDMO_REQUANTIZE]
    requantize = [spec for spec in specs if spec.kind == KIND_MEDMO_REQUANTIZE]
    results: list[dict[str, Any]] = []
    with tempfile.TemporaryDirectory(prefix="prepare2-source-") as scratch:
        SOURCE_SNAPSHOT, _digest = take_source_snapshot(Path(scratch))
        try:
            import modal  # noqa: PLC0415 - import only during preparation

            from . import prepare2_modal as remote  # noqa: PLC0415 - preparation-only image declarations

            with modal.enable_output():
                if downloads:
                    with remote.app.run():
                        results += [remote.prepare_artifact.remote(spec.to_dict(), force) for spec in downloads]
                if requantize:
                    with remote.requantize_app.run():
                        results += [remote.requantize_artifact.remote(spec.to_dict(), force) for spec in requantize]
        finally:
            SOURCE_SNAPSHOT = None
    return results


def _real_deploy(serving: ServingApp, environment: Mapping[str, str]) -> int:
    try:
        return subprocess.run(serving.deploy_command, env=dict(environment), cwd=REPOSITORY_ROOT,
                              timeout=DEPLOY_TIMEOUT_SECONDS, check=False).returncode
    except (OSError, subprocess.TimeoutExpired):
        return EXIT_FAILED


def _real_server_url(app_name: str, server_class: str) -> str | None:
    import modal  # noqa: PLC0415 - deployment-only SDK

    return modal.Server.from_name(app_name, server_class).get_url()


def _real_image_info(app_name: str, server_class: str) -> dict[str, str]:
    import modal  # noqa: PLC0415 - deployment-only SDK

    server = modal.Server.from_name(app_name, server_class)
    info = server.info(refresh=True)
    return {'modal_image_id': info.image_info.image_id, 'modal_server_id': server.object_id}


def _real_proxy_tokens() -> dict[str, bool]:
    import modal  # noqa: PLC0415 - deployment-only SDK

    return {token.token_id: bool(token.scoped) for token in modal.Workspace.from_context().proxy_tokens.list()}


def _real_create_proxy_token(label: str) -> tuple[str, str]:
    import modal  # noqa: PLC0415 - deployment-only SDK

    token = modal.Workspace.from_context().proxy_tokens.create(name=label)
    return token.token_id, token.token_secret


def _real_verify_load(command: Sequence[str], environment: Mapping[str, str], timeout: int) -> int:
    try:
        return subprocess.run(list(command), env=dict(environment), cwd=REPOSITORY_ROOT, timeout=timeout, check=False).returncode
    except (OSError, subprocess.TimeoutExpired):
        return EXIT_FAILED


def _real_runtime_check() -> int:
    try:
        return subprocess.run([sys.executable, str(RUNTIME_COST_TOOL)], cwd=REPOSITORY_ROOT,
                              timeout=RUNTIME_CHECK_TIMEOUT_SECONDS, check=False).returncode
    except (OSError, subprocess.TimeoutExpired):
        return 2


def real_operations() -> Operations:
    return Operations(_real_identity, _real_prepare, _real_deploy, _real_server_url, _real_proxy_tokens,
                      _real_create_proxy_token, _real_verify_load, _real_runtime_check, _real_image_info)


def ensure_proxy_token(ops: Operations, path: Path = PROXY_TOKEN_FILE) -> tuple[str, bool]:
    """Reuse the stored token if it is on the active account, else create one.  Never prints it."""

    listed = ops.proxy_tokens()
    stored = stored_proxy_token_id(path)
    if stored is not None and stored in listed:
        return "reused", listed[stored]
    token_id, token_secret = ops.create_proxy_token(ACCOUNT.PROXY_TOKEN_LABEL)
    write_proxy_token_file(token_id, token_secret, path)
    scoped = ops.proxy_tokens().get(token_id, False)
    return "created", scoped


# --- command line -----------------------------------------------------------

def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m scr.gpu_modal.prepare2", description=__doc__.splitlines()[0])
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("pin-image", help="print and write reviewed Modal build input pins; offline")
    coldstart = commands.add_parser('measure-coldstart', help='record external metadata-only startup observations; offline, no Modal calls')
    coldstart.add_argument('--timeline-file', type=Path, required=True)
    coldstart.add_argument('--output', type=Path, required=True, help='new evidence file outside the repository')
    plan = commands.add_parser("plan", help="print what a run would do; contacts nothing")
    plan.add_argument("--json", action="store_true")
    plan.add_argument("--endpoints-file", type=Path, help="external runtime URL file whose image evidence to report")
    run = commands.add_parser("run", help="prepare and deploy the approved generation manifest")
    run.add_argument("--yes", action="store_true", help="proceed on the active Modal account without asking")
    run.add_argument('--bootstrap', action='store_true', help='with --yes, deploy a non-serving endpoint and pin its SDK-resolved URL')
    run.add_argument('--endpoints-file', type=Path, help='runtime URL file outside the repository (mode 0600)')
    run.add_argument('--proxy-token-file', type=Path, help='runtime proxy token file outside the repository (mode 0600)')
    run.add_argument("--force", action="store_true", help="re-download even when an artifact is current")
    run.add_argument("--only", action="append", default=[], metavar="KEY", help="prepare only this artifact key")
    run.add_argument("--max-gpu-usd", type=float, default=DEFAULT_MAX_GPU_USD,
                     help=f"refuse when the GPU cost bound exceeds this (default {DEFAULT_MAX_GPU_USD:g})")
    for sub in (plan, run):
        sub.add_argument("--medmo-source", choices=MEDMO_SOURCES, default="mirror")
        sub.add_argument("--verify-load", action="store_true",
                         help="after preparing, load every model once on one GPU (costs GPU seconds)")
    return parser


def _say(out: Any, text: str = "") -> None:
    print(text, file=out, flush=True)


def read_image_evidence(endpoints_file: Path, manifest: DeploymentManifest) -> dict | None:
    try:
        value = json.loads(endpoints_file.with_suffix('.image.json').read_text())
        fields = {'modal_image_id', 'modal_server_id', 'runtime_image_digest', 'image_source', 'deployment_id', 'modal_url', *PIN_FIELDS}
        if set(value) != fields or value['image_source'] != manifest.image_source:
            return None
        if any(value[field] != getattr(manifest, field) for field in PIN_FIELDS):
            return None
        if not re.fullmatch(r'(?:sv|fu)-[A-Za-z0-9]+', value['modal_server_id']):
            return None
        if (value['runtime_image_digest'], value['deployment_id'], value['modal_url']) != (
                manifest.runtime_image_digest, manifest.deployment_id, manifest.modal_url):
            return None
        if not re.fullmatch(r'im-[A-Za-z0-9]+', value['modal_image_id']):
            return None
        return value
    except (OSError, ValueError, KeyError, TypeError):
        return None


def record_image_evidence(ops: Operations, endpoints_file: Path, manifest: DeploymentManifest, out: Any) -> None:
    metadata = ops.image_info(manifest.app_name, manifest.server_class)
    if set(metadata) != {'modal_image_id', 'modal_server_id'} or not all(
            isinstance(value, str) and re.fullmatch(pattern, value) for value, pattern in (
                (metadata['modal_image_id'], r'im-[A-Za-z0-9]+'), (metadata['modal_server_id'], r'(?:sv|fu)-[A-Za-z0-9]+'))):
        raise ValueError('Modal returned incomplete image/object metadata')
    evidence = {**metadata, 'runtime_image_digest': manifest.runtime_image_digest,
                'image_source': manifest.image_source, 'deployment_id': manifest.deployment_id,
                'modal_url': manifest.modal_url, **{field: getattr(manifest, field) for field in PIN_FIELDS}}
    _write_private_file(endpoints_file.with_suffix('.image.json'), json.dumps(evidence, indent=2, sort_keys=True) + '\n')
    _say(out, 'Image evidence: ' + json.dumps(evidence, sort_keys=True))


def main(argv: Sequence[str] | None = None, **kwargs) -> int:
    # Lifetime covers both bootstrap deploys; cleanup also runs on failures.
    with tempfile.TemporaryDirectory(prefix='prepare2-generation-') as scratch:
        try:
            return _main(argv, build_directory=Path(scratch), **kwargs)
        except OSError:
            _say(kwargs.get('out') or sys.stdout, 'REFUSED: build input or runtime file unavailable')
            return EXIT_REFUSED


def _main(argv: Sequence[str] | None = None, *, ops: Operations | None = None, out: Any = None,
         environ: Mapping[str, str] | None = None, ask: Callable[[str], str] | None = None,
         interactive: bool | None = None, endpoints_file: Path = ENDPOINTS_FILE,
         proxy_token_file: Path = PROXY_TOKEN_FILE, build_directory: Path) -> int:
    out = out or sys.stdout
    environ = dict(os.environ if environ is None else environ)
    args = _parser().parse_args(argv)
    if args.command == 'measure-coldstart':
        try:
            manifest = load_manifest()
            manifest.require_ready()
            evidence = record_coldstart(args.timeline_file, args.output, manifest, repository=REPOSITORY_ROOT)
        except (OSError, ValueError):
            _say(out, 'REFUSED: invalid cold-start metadata or evidence destination (external files required)')
            return EXIT_REFUSED
        _say(out, json.dumps({'memory_snapshot': manifest.memory_snapshot,
            'complete': evidence['complete'], 'seconds': evidence['seconds']}, sort_keys=True))
        return EXIT_OK
    if args.command == 'pin-image':
        try:
            path = Path(os.environ.get('ASSISTANT_MODAL_MANIFEST', DEFAULT_MANIFEST))
            manifest = load_manifest(path)
            if manifest.image_source != 'modal_build':
                raise ValueError('pin-image requires image_source = "modal_build"')
            before = path.read_text()
            pins = image_pins()
            after = before
            for field, pin in pins.items():
                after, count = re.subn(r'^' + field + r'\s*=\s*.*$', field + ' = ' + json.dumps(pin), after, flags=re.M)
                if count == 0:
                    after += f'\n{field} = "{pin}"\n'
                elif count != 1:
                    raise ValueError('pin-image requires a single assignment for each pin')
            if path.read_text() != before or load_manifest(path) != manifest:
                raise ValueError('manifest changed while pinning image')
            _say(out, ''.join(difflib.unified_diff(before.splitlines(keepends=True), after.splitlines(keepends=True),
                                                fromfile=str(path), tofile=str(path))))
            _write_private_file(path, after)
            path.chmod(0o644)
            _say(out, 'Pinned build inputs; review and commit before plan/run.')
            return EXIT_OK
        except (OSError, ValueError) as error:
            _say(out, f'REFUSED: {error}')
            return EXIT_REFUSED
    if args.command == "plan":
        try:
            endpoints_file = args.endpoints_file or endpoints_file
            if endpoints_file.resolve().is_relative_to(REPOSITORY_ROOT.resolve()):
                raise Refused("runtime endpoint and credential files must be outside the repository")
            manifest = load_manifest()
            try:
                if manifest.image_source == 'modal_build':
                    stage_context(manifest, build_directory)
                manifest.require_ready()
                server_options(QueryPathSettings.from_env({}))
                readiness = 'ready'
            except ValueError as error:
                readiness = str(error)
            plan = {'deployment': manifest.plan(), 'readiness': readiness,
                    'command': NAMES.live_app.deploy_command,
                    'artifacts': [spec.to_dict() for spec in build_artifacts()],
                    'retrieval': 'local; never deployed by prepare2',
                    'runtime_image_digest': manifest.runtime_image_digest,
                    'image_evidence': read_image_evidence(endpoints_file, manifest)}
        except (Refused, PlanError, ValueError) as error:
            # `build_artifacts` refuses an unpinned non-live app before a plan exists: one line, never a traceback.
            _say(out, f"REFUSED: {error}")
            return EXIT_FAILED
        _say(out, json.dumps(plan, indent=2, sort_keys=True))
        return EXIT_OK if readiness == "ready" else EXIT_REFUSED

    # Everything up to the confirmation is local: nothing has been contacted.
    if not PREPARE2_READY:
        _say(out, "REFUSED: prepare2 is not released yet (PREPARE2_READY is False); nothing was contacted")
        return EXIT_REFUSED
    interactive = sys.stdin.isatty() if interactive is None else interactive
    try:
        if args.bootstrap and not args.yes:
            raise Refused('bootstrap requires explicit --bootstrap --yes; nothing was contacted')
        if environ.get('ASSISTANT_MODAL_BOOTSTRAP'):
            raise Refused('use --bootstrap --yes, not an inherited ASSISTANT_MODAL_BOOTSTRAP override')
        endpoints_file = args.endpoints_file or endpoints_file
        proxy_token_file = args.proxy_token_file or proxy_token_file
        for runtime_path in (endpoints_file, proxy_token_file):
            if runtime_path.resolve().is_relative_to(REPOSITORY_ROOT.resolve()):
                raise Refused('runtime endpoint and credential files must be outside the repository')
        if args.verify_load:
            raise Refused('legacy co-load diagnostic is not deployed; verify generation startup in the approved Server')
        if args.medmo_source != 'mirror':
            raise Refused('production accepts only content-pinned mirror weights; requantize is not deployable')
        mismatches = account_mismatches()
        if mismatches:
            raise Refused(f"{len(mismatches)} name mismatch(es) between account_names.py and the serving code; see `plan`")
        specs = build_artifacts(medmo_source=args.medmo_source)
        manifest = load_manifest()
        manifest_path = Path(os.environ.get('ASSISTANT_MODAL_MANIFEST', DEFAULT_MANIFEST))
        manifest_before = manifest_path.read_text()
        if args.bootstrap:
            manifest.require_deployable()
            if manifest.modal_url:
                raise Refused('bootstrap requires an empty modal_url; use normal run for a pinned deployment')
        else:
            manifest.require_ready()
        _say(out, f'Image source: {manifest.image_source}')
        if manifest.image_source == 'modal_build':
            context, recipe = stage_context(manifest, build_directory)
            environ[CONTEXT_ENV], environ[DOCKERFILE_ENV] = str(context), str(recipe)
            for field in PIN_FIELDS:
                _say(out, f'{field}: {getattr(manifest, field)}')
            if ops is not None and ops.image_info is None:
                raise Refused('Modal-native deployment requires SDK image metadata collection')
        else:
            environ.pop(CONTEXT_ENV, None)
            environ.pop(DOCKERFILE_ENV, None)
            _say(out, f"Image pull Secret: {manifest.image_pull_secret or '(none; public registry)'}")
        unknown = sorted(set(args.only) - {spec.key for spec in specs})
        if unknown:
            raise Refused(f"unknown artifact keys: {unknown}")
        proofs = deploy_proofs(NAMES, environ, bootstrap=args.bootstrap)
        cost = cost_estimate(NAMES, specs, proofs, verify_load=args.verify_load)
        for line in render_cost(cost):
            _say(out, line)
        if not (args.max_gpu_usd >= 0 and cost["gpu_usd_max"] <= args.max_gpu_usd):
            raise Refused(f"the GPU cost bound ${cost['gpu_usd_max']} exceeds --max-gpu-usd {args.max_gpu_usd}")
        if not args.yes and not interactive:
            raise Refused("a real run needs --yes (or a terminal to answer y/N); nothing was contacted")
    except (Refused, PlanError, ValueError) as error:
        _say(out, f"REFUSED: {error}")
        return EXIT_REFUSED

    ops = ops or real_operations()
    try:
        identity = ops.identity()
    except Exception as error:  # noqa: BLE001 - any failure here means we cannot show the account
        _say(out, f"REFUSED: could not ask Modal which account is active ({type(error).__name__}); run `modal token new` or `modal profile activate`")
        return EXIT_REFUSED
    _say(out, f"Active Modal workspace: {identity.get('workspace') or 'UNKNOWN'} "
              f"(profile: {identity.get('profile') or '-'}; credentials: {identity.get('credentials')}; "
              f"environment: {identity.get('environment')}). Shown only; not stored.")
    try:
        if not isinstance(identity.get('workspace'), str) or not identity['workspace']:
            raise ValueError('active Modal account is not the approved university workspace')
        if args.bootstrap:
            manifest.require_deployable(workspace=identity['workspace'])
        else:
            manifest.require_ready(workspace=identity['workspace'])
    except ValueError as error:
        _say(out, f'REFUSED: {error}')
        return EXIT_REFUSED
    if not args.yes:
        answer = (ask or input)("Prepare and deploy on this account? [y/N] ")
        if answer.strip().lower() not in ("y", "yes"):
            _say(out, "REFUSED: not confirmed; nothing was created")
            return EXIT_REFUSED

    status = EXIT_OK
    selected = [spec for spec in specs if not args.only or spec.key in args.only]
    _say(out, "1/5 preparing volumes")
    for result in ops.prepare(selected, args.force):
        _say(out, "  " + json.dumps(result, sort_keys=True))

    if args.verify_load:
        live = NAMES.live_app
        timeout = proofs[live.app_name]["startup_timeout_seconds"] + proofs[live.app_name]["request_timeout_seconds"]
        code = ops.verify_load(verify_load_command(), deploy_environment(live, environ), timeout + VERIFY_LOAD_LAUNCH_MARGIN_SECONDS)
        _say(out, f"  verify-load {'passed' if code == 0 else 'FAILED'}")
        if code != 0:
            status = EXIT_FAILED

    urls: dict[str, str] = {}
    if status == EXIT_OK:
        _say(out, "2/5 deploying (manifest profile)")
        for serving in NAMES.deployed_apps:
            environment = deploy_environment(serving, environ)
            if args.bootstrap:
                environment['ASSISTANT_MODAL_BOOTSTRAP'] = '1'
            scale_to_zero_proof(serving, environment, bootstrap=args.bootstrap)
            code = ops.deploy(serving, environment)
            _say(out, f"  {serving.app_name}: {'deployed' if code == 0 else 'DEPLOY FAILED'} (manifest profile)")
            if code != 0:
                status = EXIT_FAILED
                break
    if status == EXIT_OK:
        _say(out, f"3/5 resolving endpoint URLs -> {endpoints_file.name}")
        try:
            resolved = {name: ops.server_url(name, NAMES.app(name).server_class) for name in set(ACCOUNT.ENDPOINT_VARIABLES.values())}
            urls = {variable: resolved[target] for variable, target in ACCOUNT.ENDPOINT_VARIABLES.items()}
            url = urls.get('MEDMO_SERVER_URL')
            if not isinstance(url, str):
                raise ValueError('Modal returned no Server URL')
            manifest.validate_modal_url(url)
            if args.bootstrap:
                pin_bootstrap_url(manifest_path, manifest_before, manifest, url, out)
                # The bootstrap listener never serves inference. Redeploy the
                # same digest with strict readiness and the now-pinned policy.
                for serving in NAMES.deployed_apps:
                    environment = deploy_environment(serving, environ)
                    scale_to_zero_proof(serving, environment)
                    if ops.deploy(serving, environment) != 0:
                        raise RuntimeError('pinned deployment failed; manifest retained for a normal run retry')
            if url != load_manifest().modal_url:
                raise ValueError('resolved endpoint differs from approved manifest')
            # Re-read metadata after the pinned deployment, too.
            if args.bootstrap and ops.server_url(manifest.app_name, manifest.server_class) != url:
                raise ValueError('resolved endpoint changed after the pinned deployment')
            if ops.image_info is not None:
                record_image_evidence(ops, endpoints_file, load_manifest(), out)
            _write_private_file(endpoints_file, render_endpoints_file(urls))
            for variable in sorted(urls):
                _say(out, f"  {variable} -> {ACCOUNT.ENDPOINT_VARIABLES[variable]}")
        except Exception as error:  # noqa: BLE001 - metadata may contain credentials or input text
            _say(out, f"  FAILED to resolve/pin endpoint URLs ({type(error).__name__}); runtime wiring unchanged")
            status = EXIT_FAILED
    if status == EXIT_OK:
        _say(out, f"4/5 {ACCOUNT.PROXY_TOKEN_VARIABLE} -> {proxy_token_file.name}")
        try:
            outcome, scoped = ensure_proxy_token(ops, proxy_token_file)
            _say(out, f"  {outcome} (mode 0600; the value is not shown)")
            if scoped:
                _say(out, f"  ONE MANUAL STEP: this workspace scopes proxy tokens to environments. Run "
                          f"`modal workspace proxy-tokens list`, find the token named {ACCOUNT.PROXY_TOKEN_LABEL!r}, and "
                          "`modal workspace proxy-tokens allow <that id> <your environment>`.")
        except Exception as error:  # noqa: BLE001 - never echo token material
            _say(out, f"  FAILED to create the proxy token ({type(error).__name__}). ONE MANUAL STEP: create a proxy token "
                      "in the Modal dashboard (Settings -> Proxy Auth Tokens) and write "
                      f"`{ACCOUNT.PROXY_TOKEN_VARIABLE}=<token id>.<token secret>` to {proxy_token_file} with mode 0600.")
            status = EXIT_FAILED

    _say(out, "5/5 runtime check (tools/check_modal_runtime_cost.py, read-only)")
    check = ops.runtime_check()
    meaning = {0: "nothing stray reported", 1: "WARNING: see the report above"}.get(
        check, "COULD NOT LOOK -- this is not an all-clear; a container may be billing")
    _say(out, f"  exit {check}: {meaning}")
    _say(out, "  Serving capacity follows the approved manifest; preparation was ephemeral.")
    if status == EXIT_OK:
        _say(out, "")
        _say(out, f"Done. Start the project: {START_COMMAND}")
    else:
        _say(out, "Not finished; fix the failure above and rerun the same command (completed steps are skipped).")
    return status


if __name__ == "__main__":
    # Re-enter through the real module name so Modal resolves the functions
    # as ``scr.gpu_modal.prepare2`` inside the container, not ``__main__``.
    from scr.gpu_modal import prepare2 as _prepare2

    sys.exit(_prepare2.main())
