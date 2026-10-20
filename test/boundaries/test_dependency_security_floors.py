"""Supply-chain guard: every declared pillow meets the security floor (MVP-6.2a).

``pillow 11.3.0`` carried 18 pip-audit advisories (13 of them HIGH in Trivy).
12.1.1 fixes one of them, 12.2.0 five more, and 12.3.0 the remaining twelve, so
12.3.0 is the lowest release that closes all of them.  Each dependency manifest
that declares pillow must therefore admit nothing older than
``SECURITY_FLOORS["pillow"]``.

What this module pins, each direction failing on its own:

* ``MANIFESTS`` equals the set of manifests discovered in the repository's own
  files (``git ls-files --cached --others --exclude-standard``, so a file git
  ignores, such as a local ``venv/`` or ``build/``, is not one).  Discovered
  shapes: ``requirements*.txt`` and ``constraints*.txt``; ``Dockerfile``, ``*.Dockerfile``,
  ``Dockerfile.*`` and the same ``Containerfile`` names; ``pyproject.toml``
  (``[project]`` dependencies and optional dependencies, ``[build-system]``
  requires, ``[dependency-groups]``); ``setup.py`` (literal ``install_requires``,
  ``extras_require``, ``setup_requires``, ``tests_require``); and any
  non-test ``.py`` file that defines a Modal image (``.pip_install(``,
  ``.uv_pip_install(``, ``.run_commands(``, ``.dockerfile_commands(``,
  ``.micromamba_install(``).  A new manifest of one of these shapes fails until
  it is listed.  Shapes outside this list are named under "Known blind spots";
* every pillow declaration in those manifests has a lower bound (``>=``,
  ``==``, ``~=``, ``===``) at or above the floor, whatever its environment
  marker says.  ``<13``, ``!=11.3.0`` and a bare ``pillow`` have no lower bound
  and fail.  A Dockerfile ``RUN sh -c "pip install ..."`` (or ``bash -ec``, in
  shell or exec form) is read inside the ``-c`` script;
* a location -- a wheel or sdist path or URL, ``-e``/``--editable``, a VCS URL,
  in a requirements file, a ``pip install`` or a Modal image -- declares every
  floored package its file name, ``#egg=`` fragment or path names, with *no*
  lower bound (the bytes behind a location carry no version a specifier can
  state), so ``/wheels/pillow-11.3.0-...whl`` and
  ``git+https://github.com/python-pillow/Pillow@11.3.0`` fail like
  ``pillow @ URL`` does, whatever version the name claims;
* a ``-r``/``-c`` target (``--requirement``, ``--constraint``, attached or
  ``=`` forms) must be named ``requirements*.txt`` or ``constraints*.txt`` --
  the names discovery reads -- or the scan raises; ``uv add``, ``poetry add``,
  ``pdm add``, ``pixi add``, ``pipenv install``, ``conda``/``mamba``/
  ``micromamba install`` and ``easy_install`` raise too (``uv pip install`` is
  read as ``pip install``);
* the manifests that build an image which decodes a student's image --
  ``REQUIRED_DECLARATIONS`` -- declare pillow exactly once, counting only a
  declaration whose environment marker holds in every ``TARGET_ENVIRONMENTS``
  entry.  Without the line, ``python-pptx`` (``Pillow>=3.3.2``) would pull
  pillow in with no floor, and the floor check would pass on nothing; a line
  whose marker is false on the target (``; python_version < "3.0"``) is the same
  as no line;
* ``DEFERRED_BELOW_FLOOR`` is the reviewed, temporary exception list and must be
  exactly the set of manifests below the floor: a deferral that is no longer
  needed fails, so it is removed when its item lands;
* the installed pillow (this test environment) meets the floor;
* ``make image-smoke`` asserts the same floor inside the built API image: its
  ``python -c`` program is parsed, and it must import ``PIL``, ``PIL.Image`` and
  ``pptx`` and hold exactly one top-level ``assert`` comparing the parsed
  ``PIL.__version__`` with ``>=`` against the floor, before its success line.
  Because an ``assert`` vanishes under ``-O`` or a ``PYTHONOPTIMIZE`` the image
  or its base image sets (which no reading of the Makefile can see), the
  program must first run ``sys.flags.optimize and sys.exit(...)``, before
  every ``assert``, so a stripped smoke exits non-zero instead of printing
  success.

The scanner reads text only: no application module is imported, no network is
reached.  ``packaging`` is the parser pip itself uses.

The first decoder of a student's image is not ours.  Raven decodes every upload
on the Frappe server before anything reaches this repository's services
(``raven/api/upload_file.py``: ``Image.open``, ``ImageOps.exif_transpose`` and a
JPEG re-save, ``optimize_image``, then ``thumbnail`` and ``blurhash`` for every
image), with the pillow of the Frappe bench virtualenv: the digest-pinned
``frappe/bench`` image in the isolated stack and the university's own bench in
production.  No manifest here declares that pillow, this guard cannot see it,
and CLAUDE.md section 1.2 forbids touching the university's.  It is a recorded
residual risk for MVP-7, not something this module closes.

Known blind spots, by name: a ``pip install`` driven by a variable
(``pip install $PKGS``) or a requirement assembled at build time; a local
directory or URL whose path names no floored package (``pip install
/tmp/raven-service-auth``: what it installs is known only after its build);
an installer word not adjacent to its verb (``uv --quiet add``); a package
pulled in transitively by something other than a declaration here (the floor is
then the resolver's choice -- ``REQUIRED_DECLARATIONS`` exists for that reason);
a package a base image already ships (``lmsysorg/sglang``, ``frappe/bench``); an
OS package (``apt-get install python3-pil``, Modal ``.apt_install``); a
Dockerfile heredoc ``RUN <<EOF``; a script a ``RUN`` line executes (``RUN
./install.sh``); a ``python -c`` that calls pip; and the Frappe/Raven bench
pillow above.  A Modal image argument this scanner cannot resolve to literal
strings is not a blind spot: it raises.  ``pip-audit`` and Trivy in the 8
checks are the backstop for the rest.
"""
from __future__ import annotations

import ast
import importlib.metadata
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tomllib
from pathlib import Path
from typing import NamedTuple

import pytest
from packaging.markers import Marker
from packaging.requirements import InvalidRequirement, Requirement
from packaging.specifiers import SpecifierSet
from packaging.utils import (
    InvalidSdistFilename,
    InvalidWheelFilename,
    canonicalize_name,
    parse_sdist_filename,
    parse_wheel_filename,
)
from packaging.version import InvalidVersion, Version

ROOT = Path(__file__).resolve().parents[2]

# MVP-6.2a: closes the 18 pip-audit advisories against pillow 11.3.0.
SECURITY_FLOORS: dict[str, Version] = {"pillow": Version("12.3.0")}

# Manifests that must declare each floored package exactly once: the API image
# (python-pptx brings pillow in), the test environment, and the model gateway,
# the first service *we own* that decodes a student's image bytes.  Raven/Frappe
# decodes the upload before it with the bench's own pillow, which this guard
# cannot see (module docstring; residual risk for MVP-7).
REQUIRED_DECLARATIONS = frozenset(
    {
        "requirements-api.txt",
        "requirements-test.txt",
        "scr/gpu_modal/gateway/requirements.txt",
    }
)


def _environment(sys_platform: str, platform_system: str, platform_machine: str) -> dict[str, str]:
    return {
        "implementation_name": "cpython",
        "implementation_version": "3.12.0",
        "os_name": "posix",
        "platform_machine": platform_machine,
        "platform_python_implementation": "CPython",
        "platform_release": "",
        "platform_system": platform_system,
        "platform_version": "",
        "python_full_version": "3.12.0",
        "python_version": "3.12",
        "sys_platform": sys_platform,
    }


# Where the required manifests are installed: the 3.12 Linux images (built on
# amd64 CI or an arm64 workstation) and the local macOS arm64 ``.venv``.
TARGET_ENVIRONMENTS: tuple[dict[str, str], ...] = (
    _environment("linux", "Linux", "x86_64"),
    _environment("linux", "Linux", "aarch64"),
    _environment("darwin", "Darwin", "arm64"),
)

# Every dependency manifest the repository's own files contain (set equality
# with ``_discovered_manifests``; the shapes are listed in the module docstring).
MANIFESTS = frozenset(
    {
        "requirements-api.txt",
        "requirements-chat.txt",
        "requirements-release.txt",
        "infrastructure/images/api.Dockerfile",
        "infrastructure/retrieval/Dockerfile",
        "infrastructure/retrieval/requirements-input.txt",
        "infrastructure/retrieval/requirements-lock.txt",
        "requirements-test.txt",
        "scr/requirements.txt",
        "scr/gpu_modal/gateway/requirements.txt",
        "infrastructure/mvp_validation/Dockerfile",
        "infrastructure/mvp_validation/Dockerfile.ops",
        "infrastructure/raven_isolated/api.Dockerfile",
        "scr/gpu_modal/gateway/Dockerfile",
        "scr/gpu_modal/query_path_inference/Dockerfile",
        "scr/gpu_modal/retrieval_server/Dockerfile",
        "scr/gpu_modal/query_path_inference/requirements-generation.txt",
        "pyproject.toml",
        "scr/pyproject.toml",
        "scr/shared/pyproject.toml",
        "bridge/pyproject.toml",
        "bridge/setup.py",
        "scr/gpu_modal/prepare2_modal.py",
    }
)

# Reviewed and temporary.  Each entry must still be below the floor.
DEFERRED_BELOW_FLOOR: dict[tuple[str, str], str] = {
    ("scr/gpu_modal/prepare2_modal.py", "pillow"): (
        "MVP-6.2b: Modal quantization image (quantize_image) installs "
        "scr/gpu_modal/prepare2.py QUANTIZE_PACKAGES, a bare \"pillow\"; Modal "
        "transfer path, needs prepare2 plan before/after"
    ),
}

# Used only when ``root`` is not a git work tree (the scratch trees below), or
# git is not installed.
_FALLBACK_SKIPPED_DIRS = frozenset(
    {
        ".git",
        ".venv",
        "venv",
        ".cache",
        ".claude",
        ".pytest_cache",
        ".mypy_cache",
        ".ruff_cache",
        ".tox",
        "__pycache__",
        "node_modules",
        "build",
        "dist",
    }
)
_CONTAINER_FILES = ("Dockerfile", "Containerfile")
_MODAL_IMAGE_CALL = re.compile(
    r"\.(?:(?:uv_)?pip_install\w*|run_commands|dockerfile_commands|micromamba_install)\s*\("
)
_MODAL_PACKAGE_METHODS = frozenset({"pip_install", "uv_pip_install"})
_MODAL_SHELL_METHODS = frozenset({"run_commands"})
_MODAL_DOCKERFILE_METHODS = frozenset({"dockerfile_commands"})
_SETUP_KEYWORDS = frozenset({"install_requires", "extras_require", "setup_requires", "tests_require"})
_LOWER_BOUND_OPERATORS = frozenset({">=", "==", "~=", "==="})
_COMMENT = re.compile(r"(^|\s)#.*$")
_TRAILING_OPTION = re.compile(r"\s+--?[A-Za-z][\w-]*(=\S*)?(\s+|$)")
# pip install options that consume the following word.
_OPTIONS_WITH_VALUE = frozenset(
    {
        "-r",
        "--requirement",
        "-c",
        "--constraint",
        "-e",
        "--editable",
        "-i",
        "--index-url",
        "--extra-index-url",
        "-f",
        "--find-links",
        "-t",
        "--target",
        "--prefix",
        "--root",
        "--src",
        "--platform",
        "--python-version",
        "--implementation",
        "--abi",
        "--only-binary",
        "--no-binary",
        "--progress-bar",
        "--upgrade-strategy",
        "--trusted-host",
        "--cache-dir",
        "--log",
    }
)
_REFERENCE_OPTIONS = frozenset({"-r", "--requirement", "-c", "--constraint"})
_EDITABLE_OPTIONS = frozenset({"-e", "--editable"})
_ARCHIVE_SUFFIXES = (".whl", ".tar.gz", ".tgz", ".tar.bz2", ".tar.xz", ".zip")
# Installers whose arguments this guard does not parse: seeing one raises.
_UNREAD_INSTALLERS = frozenset(
    {
        ("uv", "add"),
        ("poetry", "add"),
        ("pdm", "add"),
        ("pixi", "add"),
        ("pipenv", "install"),
        ("conda", "install"),
        ("mamba", "install"),
        ("micromamba", "install"),
    }
)
_SHELL_SEPARATORS = frozenset({"&&", "||", ";", "|", "&", "(", ")"})
_SHELLS = frozenset({"sh", "bash", "dash", "ash", "zsh", "ksh"})
_SHELL_OPTIONS_WITH_VALUE = frozenset({"-o", "+o", "-O", "+O"})
_MAX_SHELL_NESTING = 4


class Declaration(NamedTuple):
    package: str
    specifier: SpecifierSet
    line: int
    marker: Marker | None


def applies_everywhere(declaration: Declaration) -> bool:
    """Whether the declaration's marker holds in every target environment."""
    if declaration.marker is None:
        return True
    return all(declaration.marker.evaluate(environment) for environment in TARGET_ENVIRONMENTS)


def _is_container_file(name: str) -> bool:
    if name.endswith(".dockerignore"):
        return False
    return any(
        name == base or name.endswith("." + base) or name.startswith(base + ".") for base in _CONTAINER_FILES
    )


def _is_requirements_name(name: str) -> bool:
    return name.startswith(("requirements", "constraints")) and name.endswith(".txt")


def manifest_kind(path: str) -> str:
    name = Path(path).name
    if name == "setup.py":
        return "setup.py"
    if name.endswith(".py"):
        return "python-image"
    if name == "pyproject.toml":
        return "pyproject"
    if _is_container_file(name):
        return "dockerfile"
    if _is_requirements_name(name):
        return "requirements"
    raise ValueError(f"{path}: not a manifest shape this guard reads")


def _logical_lines(text: str, *, dockerfile: bool) -> list[tuple[int, str]]:
    """Join backslash continuations; return ``(first line number, text)``."""
    lines: list[tuple[int, str]] = []
    pending: list[str] = []
    start = 0
    for number, raw in enumerate(text.splitlines(), start=1):
        if pending and dockerfile and raw.strip().startswith("#"):
            continue  # Docker drops comment lines inside a continuation.
        if not pending:
            start = number
        stripped = raw.rstrip()
        if stripped.endswith("\\"):
            pending.append(stripped[:-1])
            continue
        pending.append(stripped)
        lines.append((start, " ".join(pending)))
        pending = []
    if pending:
        lines.append((start, " ".join(pending)))
    return lines


def _has_archive_suffix(token: str) -> bool:
    return token.split("#", 1)[0].split("?", 1)[0].lower().endswith(_ARCHIVE_SUFFIXES)


def _is_location(token: str) -> bool:
    """Whether pip reads ``token`` as a path or URL rather than a requirement.

    ``pillow-11.3.0-cp312-...whl`` parses as a (strange) requirement name, but
    pip installs it as a file, so an archive suffix makes a location too.
    """
    if token.startswith((".", "/", "~", "$")):
        return True
    try:
        Requirement(token)
    except InvalidRequirement:
        return "://" in token or "/" in token or _has_archive_suffix(token)
    return _has_archive_suffix(token)


def _location_declarations(location: str, line: int) -> list[Declaration]:
    """The floored packages a wheel/sdist path, URL or VCS reference installs.

    The bytes behind a location are not pinned by any version a specifier can
    state, so each package found has no lower bound -- the same verdict as
    ``pillow @ URL``.  The name comes from the wheel or sdist file name, the
    ``#egg=`` fragment, or a floored name anywhere in the location (a VCS URL
    such as ``git+https://github.com/python-pillow/Pillow@11.3.0``).  A local
    directory or URL that names none of them yields nothing (module docstring).
    """
    target, _separator, fragment = location.partition("#")
    base = target.split("?", 1)[0].rstrip("/").rsplit("/", 1)[-1]
    names: set[str] = set()
    try:
        if base.lower().endswith(".whl"):
            names.add(canonicalize_name(parse_wheel_filename(base)[0]))
        elif base.lower().endswith((".tar.gz", ".zip")):
            names.add(canonicalize_name(parse_sdist_filename(base)[0]))
    except (InvalidWheelFilename, InvalidSdistFilename):
        pass
    egg = re.search(r"(?:^|&)egg=([A-Za-z0-9._-]+)", fragment)
    if egg:
        names.add(canonicalize_name(egg.group(1)))
    normalised = re.sub(r"[-_.]+", "-", location.lower())
    for package in SECURITY_FLOORS:
        if re.search(rf"(?<![a-z0-9]){re.escape(package)}(?![a-z0-9])", normalised):
            names.add(package)
    return [Declaration(name, SpecifierSet(), line, None) for name in sorted(names)]


def _check_reference(value: str) -> None:
    """A ``-r``/``-c`` target must be a file this guard discovers and reads."""
    if not _is_requirements_name(Path(value).name):
        raise ValueError(
            f"-r/-c {value!r} is not a requirements*.txt or constraints*.txt file, so this guard never reads it"
        )


def _option_value(words: list[str]) -> tuple[str, str]:
    """``(option, value)`` for ``-r x``, ``-rx``, ``--requirement x`` and ``--requirement=x``."""
    first = words[0]
    if first.startswith("--"):
        option, equals, value = first.partition("=")
        if equals:
            return option, value
        return option, words[1] if len(words) > 1 else ""
    if len(first) > 2:
        return first[:2], first[2:]
    return first, words[1] if len(words) > 1 else ""


def _token_declarations(token: str, line: int) -> list[Declaration]:
    if _is_location(token):
        return _location_declarations(token, line)
    return [_declaration(token, line)]


def _declaration(token: str, line: int) -> Declaration:
    try:
        requirement = Requirement(token)
    except InvalidRequirement as error:
        raise ValueError(f"line {line}: unparseable requirement {token!r}: {error}") from None
    specifier = SpecifierSet() if requirement.url else requirement.specifier
    return Declaration(canonicalize_name(requirement.name), specifier, line, requirement.marker)


def _requirements_declarations(text: str) -> list[Declaration]:
    found: list[Declaration] = []
    for line, logical in _logical_lines(text, dockerfile=False):
        content = _COMMENT.sub("", logical).strip()
        if not content:
            continue
        words = content.split()
        if content.startswith("-"):
            option, value = _option_value(words)
            if option in _EDITABLE_OPTIONS:
                found.extend(_token_declarations(value, line))
            elif option in _REFERENCE_OPTIONS:
                _check_reference(value)
            continue  # --index-url and the other global options declare nothing.
        if _is_location(words[0]):
            found.extend(_location_declarations(words[0], line))
            continue
        # Per-requirement options (``--hash=...``) follow the specifier.
        content = _TRAILING_OPTION.split(content, maxsplit=1)[0].strip()
        found.append(_declaration(content, line))
    return found


def _shell_words(command: str) -> list[str]:
    lexer = shlex.shlex(command, posix=True, punctuation_chars=True)
    lexer.whitespace_split = True
    return list(lexer)


def _inline_scripts(command: list[str]) -> list[str]:
    """Scripts handed to a shell with ``-c`` (``sh -c "..."``, ``bash -o pipefail -ec '...'``)."""
    scripts: list[str] = []
    for index, word in enumerate(command):
        if Path(word).name not in _SHELLS:
            continue
        position = index + 1
        while position < len(command) and command[position][:1] in ("-", "+"):
            flag = command[position]
            if flag in _SHELL_OPTIONS_WITH_VALUE:
                position += 2
                continue
            if not flag.startswith("--") and "c" in flag[1:]:
                if position + 1 < len(command):
                    scripts.append(command[position + 1])
                break
            position += 1
    return scripts


def _pip_install_arguments(words: list[str], depth: int = 0) -> list[str]:
    """Package arguments of every ``pip install`` in a shell command list."""
    if depth > _MAX_SHELL_NESTING:
        raise ValueError("shell -c nesting is deeper than this guard reads")
    commands: list[list[str]] = [[]]
    for word in words:
        if word in _SHELL_SEPARATORS:
            commands.append([])
        else:
            commands[-1].append(word)
    arguments: list[str] = []
    for command in commands:
        for script in _inline_scripts(command):
            arguments.extend(_pip_install_arguments(_shell_words(script), depth + 1))
        for index, word in enumerate(command[:-1]):
            if (Path(word).name, command[index + 1]) in _UNREAD_INSTALLERS:
                raise ValueError(f"`{Path(word).name} {command[index + 1]}` installs packages this guard does not read")
        if any(Path(word).name == "easy_install" for word in command):
            raise ValueError("`easy_install` installs packages this guard does not read")
        for index, word in enumerate(command[:-1]):
            if Path(word).name.startswith("pip") and command[index + 1] == "install":
                rest = command[index + 2 :]
                break
        else:
            continue
        skip_next = False
        for position, word in enumerate(rest):
            if skip_next:
                skip_next = False
                continue
            if word.startswith("-") and not set(word) <= set("<>"):
                option, value = _option_value(rest[position:])
                if option in _EDITABLE_OPTIONS | _REFERENCE_OPTIONS:
                    if option in _EDITABLE_OPTIONS:
                        arguments.append(value)  # a location: read by ``_token_declarations``
                    else:
                        _check_reference(value)
                    attached = "=" in word if word.startswith("--") else len(word) > 2
                    skip_next = not attached  # the value was the next word
                    continue
            if word in _OPTIONS_WITH_VALUE or set(word) <= set("<>"):
                skip_next = True  # an option's value, or a shell redirection's target
                continue
            if word.startswith("-"):
                continue
            arguments.append(word)  # a requirement, or a location
    return arguments


def _run_words(command: str) -> list[str]:
    """A ``RUN`` command's words: exec form when it is a JSON array, else shell form."""
    if command.lstrip().startswith("["):
        try:
            parsed = json.loads(command)
        except json.JSONDecodeError:
            pass  # Docker runs an invalid JSON array as a shell command too.
        else:
            if isinstance(parsed, list):
                return [str(word) for word in parsed]
    return _shell_words(command)


def _dockerfile_declarations(text: str) -> list[Declaration]:
    found: list[Declaration] = []
    for line, logical in _logical_lines(text, dockerfile=True):
        stripped = logical.strip()
        if not re.match(r"(?i)RUN\s", stripped):
            continue
        command = re.sub(r"(?i)^RUN\s+(--\S+\s+)*", "", stripped)
        for token in _pip_install_arguments(_run_words(command)):
            found.extend(_token_declarations(token, line))
    return found


def _line_of(text: str, entry: str) -> int:
    for number, raw in enumerate(text.splitlines(), start=1):
        if f'"{entry}"' in raw or f"'{entry}'" in raw:
            return number
    return 1


def _pyproject_declarations(text: str) -> list[Declaration]:
    data = tomllib.loads(text)
    found: list[Declaration] = []

    def add(entries: object, where: str) -> None:
        if not isinstance(entries, list):
            raise ValueError(f"{where} is not a list")
        for entry in entries:
            if where.startswith("[dependency-groups]") and isinstance(entry, dict) and set(entry) == {"include-group"}:
                continue
            if not isinstance(entry, str):
                raise ValueError(f"{where}: {entry!r} is not a requirement string")
            found.append(_declaration(entry, _line_of(text, entry)))

    project = data.get("project", {})
    dynamic = set(project.get("dynamic", ()))
    if dynamic & {"dependencies", "optional-dependencies"}:
        raise ValueError(f"[project] declares dynamic {sorted(dynamic)}; this guard cannot read them")
    if "dependencies" in project:
        add(project["dependencies"], "[project].dependencies")
    for group, entries in project.get("optional-dependencies", {}).items():
        add(entries, f"[project.optional-dependencies].{group}")
    if "requires" in data.get("build-system", {}):
        add(data["build-system"]["requires"], "[build-system].requires")
    for group, entries in data.get("dependency-groups", {}).items():
        add(entries, f"[dependency-groups].{group}")
    return found


def _call_name(function: ast.expr) -> str | None:
    if isinstance(function, ast.Name):
        return function.id
    if isinstance(function, ast.Attribute):
        return function.attr
    return None


def _literal_strings(node: ast.expr, where: str) -> list[tuple[str, int]]:
    if not isinstance(node, (ast.List, ast.Tuple)):
        raise ValueError(f"line {node.lineno}: {where} is not a literal list")
    values: list[tuple[str, int]] = []
    for element in node.elts:
        if not (isinstance(element, ast.Constant) and isinstance(element.value, str)):
            raise ValueError(f"line {element.lineno}: {where} holds a non-literal entry")
        values.append((element.value, element.lineno))
    return values


def _setup_py_declarations(text: str) -> list[Declaration]:
    tree = ast.parse(text)
    calls = [node for node in ast.walk(tree) if isinstance(node, ast.Call) and _call_name(node.func) == "setup"]
    if not calls:
        raise ValueError("setup.py calls no setup()")
    found: list[Declaration] = []
    for call in calls:
        if any(keyword.arg is None for keyword in call.keywords):
            raise ValueError(f"line {call.lineno}: setup(**kwargs) cannot be read")
        for keyword in call.keywords:
            if keyword.arg not in _SETUP_KEYWORDS:
                continue
            if keyword.arg == "extras_require":
                if not isinstance(keyword.value, ast.Dict):
                    raise ValueError(f"line {keyword.value.lineno}: extras_require is not a literal dict")
                groups = list(keyword.value.values)
            else:
                groups = [keyword.value]
            for group in groups:
                for entry, line in _literal_strings(group, keyword.arg):
                    found.append(_declaration(entry, line))
    return found


def _module_path(root: Path, dotted: str) -> str | None:
    for candidate in (dotted.replace(".", "/") + ".py", dotted.replace(".", "/") + "/__init__.py"):
        if (root / candidate).is_file():
            return candidate
    return None


def _module_aliases(root: Path, path: str, tree: ast.Module) -> dict[str, str]:
    """Top-level ``import``/``from ... import`` names that bind a repository module."""
    package = Path(path).parent.as_posix().replace("/", ".")
    aliases: dict[str, str] = {}
    for node in tree.body:
        if isinstance(node, ast.Import):
            for alias in node.names:
                found = _module_path(root, alias.name)
                if found and alias.asname:
                    aliases[alias.asname] = found
        elif isinstance(node, ast.ImportFrom):
            if node.level:
                parts = package.split(".") if package not in ("", ".") else []
                base_parts = parts[: len(parts) - (node.level - 1)] if node.level > 1 else parts
                base = ".".join(base_parts + ([node.module] if node.module else []))
            else:
                base = node.module or ""
            for alias in node.names:
                found = _module_path(root, f"{base}.{alias.name}" if base else alias.name)
                if found:
                    aliases[alias.asname or alias.name] = found
    return aliases


def _module_constant(tree: ast.Module, name: str, where: str) -> list[tuple[str, int]]:
    for node in tree.body:
        targets: list[ast.expr] = []
        value: ast.expr | None = None
        if isinstance(node, ast.Assign):
            targets, value = node.targets, node.value
        elif isinstance(node, ast.AnnAssign) and node.value is not None:
            targets, value = [node.target], node.value
        if value is not None and any(isinstance(target, ast.Name) and target.id == name for target in targets):
            return _literal_strings(value, f"{where}.{name}")
    raise ValueError(f"{where} defines no top-level {name}")


def _modal_arguments(
    root: Path, path: str, tree: ast.Module, argument: ast.expr
) -> tuple[list[tuple[str, int]], set[str]]:
    """Resolve one image-method argument to literal strings; also return the modules read."""
    if isinstance(argument, ast.Constant) and isinstance(argument.value, str):
        return [(argument.value, argument.lineno)], set()
    if isinstance(argument, (ast.List, ast.Tuple)):
        return _literal_strings(argument, "an image argument"), set()
    if isinstance(argument, ast.Starred):
        value = argument.value
        if isinstance(value, ast.Name):
            return _module_constant(tree, value.id, path), set()
        if isinstance(value, ast.Attribute) and isinstance(value.value, ast.Name):
            module = _module_aliases(root, path, tree).get(value.value.id)
            if module is not None:
                other = ast.parse((root / module).read_text(encoding="utf-8"))
                return _module_constant(other, value.attr, module), {module}
    raise ValueError(f"line {argument.lineno}: an image argument this guard cannot resolve to literal strings")


def _python_image(root: Path, path: str) -> tuple[list[Declaration], set[str]]:
    tree = ast.parse((root / path).read_text(encoding="utf-8"))
    found: list[Declaration] = []
    modules: set[str] = set()
    for node in ast.walk(tree):
        if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)):
            continue
        method = node.func.attr
        if not _MODAL_IMAGE_CALL.match("." + method + "("):
            continue
        if method not in _MODAL_PACKAGE_METHODS | _MODAL_SHELL_METHODS | _MODAL_DOCKERFILE_METHODS:
            raise ValueError(f"{path}:{node.lineno}: .{method}() is not read by this guard")
        if node.keywords and method in _MODAL_PACKAGE_METHODS and any(
            keyword.arg is None for keyword in node.keywords
        ):
            raise ValueError(f"{path}:{node.lineno}: .{method}(**kwargs) cannot be read")
        strings: list[tuple[str, int]] = []
        for argument in node.args:
            resolved, read = _modal_arguments(root, path, tree, argument)
            strings.extend(resolved)
            modules |= read
        if method in _MODAL_PACKAGE_METHODS:
            for entry, line in strings:
                found.extend(_token_declarations(entry, line))
        elif method in _MODAL_SHELL_METHODS:
            for entry, line in strings:
                for token in _pip_install_arguments(_shell_words(entry)):
                    found.extend(_token_declarations(token, line))
        else:
            text = "\n".join(entry for entry, _line in strings)
            found.extend(
                declaration._replace(line=node.lineno) for declaration in _dockerfile_declarations(text)
            )
    return found, modules


def declarations(text: str, kind: str) -> list[Declaration]:
    """Every declaration a single-file manifest makes (Modal images: ``_manifest_declarations``)."""
    if kind == "requirements":
        return _requirements_declarations(text)
    if kind == "dockerfile":
        return _dockerfile_declarations(text)
    if kind == "pyproject":
        return _pyproject_declarations(text)
    if kind == "setup.py":
        return _setup_py_declarations(text)
    raise ValueError(f"unknown manifest kind {kind!r}")


def floor(specifier: SpecifierSet) -> Version | None:
    """The highest lower bound any clause sets, or ``None`` if none does.

    ``>`` is deliberately not a floor: ``>12.2.0`` admits 12.2.1.  A wildcard
    ``==12.*`` counts as ``12``, which is conservative.
    """
    bounds: list[Version] = []
    for clause in specifier:
        if clause.operator not in _LOWER_BOUND_OPERATORS:
            continue
        version = clause.version.removesuffix(".*")
        try:
            bounds.append(Version(version))
        except InvalidVersion:
            continue
    return max(bounds) if bounds else None


def _manifest_declarations(root: Path, path: str) -> list[Declaration]:
    kind = manifest_kind(path)
    if kind == "python-image":
        return _python_image(root, path)[0]
    return declarations((root / path).read_text(encoding="utf-8"), kind)


def violations(root: Path, manifests: frozenset[str] = MANIFESTS) -> set[tuple[str, str, str]]:
    """``(manifest, package, specifier)`` for every declaration below its floor.

    Markers are ignored here on purpose: a below-floor line counts even when its
    marker looks false for today's targets.
    """
    found: set[tuple[str, str, str]] = set()
    for path in sorted(manifests):
        for declaration in _manifest_declarations(root, path):
            required = SECURITY_FLOORS.get(declaration.package)
            if required is None:
                continue
            lower = floor(declaration.specifier)
            if lower is None or lower < required:
                found.add((path, declaration.package, str(declaration.specifier)))
    return found


def declaration_counts(root: Path) -> dict[tuple[str, str], int]:
    """How often each required manifest declares each floored package for every target."""
    counts: dict[tuple[str, str], int] = {}
    for path in sorted(REQUIRED_DECLARATIONS):
        names = [found.package for found in _manifest_declarations(root, path) if applies_everywhere(found)]
        for package in SECURITY_FLOORS:
            counts[(path, package)] = names.count(package)
    return counts


def _git_listed_files(root: Path) -> list[str] | None:
    """The work tree's files git does not ignore, or ``None`` if ``root`` is not a work tree."""
    git = shutil.which("git")
    if git is None:
        return None
    top = subprocess.run(
        [git, "-C", str(root), "rev-parse", "--show-toplevel"], capture_output=True, text=True, check=False
    )
    if top.returncode != 0 or Path(top.stdout.strip()).resolve() != root.resolve():
        return None
    listed = subprocess.run(
        [git, "-C", str(root), "ls-files", "-z", "--cached", "--others", "--exclude-standard"],
        capture_output=True,
        check=True,
    )
    paths = {path for path in listed.stdout.decode("utf-8").split("\0") if path}
    return sorted(path for path in paths if (root / path).is_file())


def _candidate_files(root: Path) -> list[str]:
    listed = _git_listed_files(root)
    if listed is not None:
        return listed
    found: list[str] = []
    for directory, subdirectories, files in os.walk(root):
        subdirectories[:] = [name for name in subdirectories if name not in _FALLBACK_SKIPPED_DIRS]
        found.extend((Path(directory) / name).relative_to(root).as_posix() for name in files)
    return sorted(found)


def _discovered_manifests(root: Path) -> set[str]:
    found: set[str] = set()
    for path in _candidate_files(root):
        name = Path(path).name
        if name.endswith(".py"):
            if name == "setup.py":
                found.add(path)
            elif not path.startswith("test/") and _MODAL_IMAGE_CALL.search(
                (root / path).read_text(encoding="utf-8", errors="replace")
            ):
                found.add(path)
            continue
        if (
            name == "pyproject.toml"
            or _is_container_file(name)
            or _is_requirements_name(name)
        ):
            found.add(path)
    return found


_SMOKE_VERSION_EXPRESSION = "tuple(int(p) for p in PIL.__version__.split('.')[:3])"
_SMOKE_SUCCESS = "offline_import_smoke_ok"


def _smoke_program(makefile: str) -> str:
    recipe = re.search(r"^image-smoke:[^\n]*\n((?:\t.*\n?)+)", makefile, re.MULTILINE)
    assert recipe, "Makefile has no image-smoke recipe"
    command = " ".join(part.strip() for part in recipe.group(1).replace("\\\n", " ").splitlines() if part.strip())
    assert "PYTHONOPTIMIZE" not in command, "image-smoke must not strip its asserts"
    words = shlex.split(command)
    assert not {"-O", "-OO"} & set(words), "image-smoke must not strip its asserts"
    positions = [index for index, word in enumerate(words) if word == "-c"]
    assert len(positions) == 1 and positions[0] + 1 < len(words), "image-smoke must run one python -c program"
    return words[positions[0] + 1]


_SMOKE_OPTIMIZE_FLAG = ast.dump(ast.parse("sys.flags.optimize", mode="eval").body)
_SMOKE_EXIT = ast.dump(ast.parse("sys.exit", mode="eval").body)


def _is_optimize_guard(node: ast.stmt) -> bool:
    """``sys.flags.optimize and sys.exit(...)`` as an expression statement."""
    if not (isinstance(node, ast.Expr) and isinstance(node.value, ast.BoolOp)):
        return False
    operation = node.value
    return (
        isinstance(operation.op, ast.And)
        and len(operation.values) == 2
        and ast.dump(operation.values[0]) == _SMOKE_OPTIMIZE_FLAG
        and isinstance(operation.values[1], ast.Call)
        and ast.dump(operation.values[1].func) == _SMOKE_EXIT
        and bool(operation.values[1].args)
    )


def _smoke_floor(makefile: str) -> tuple[int, ...]:
    """The pillow floor ``make image-smoke`` asserts; ``AssertionError`` if it asserts none."""
    program = ast.parse(_smoke_program(makefile))
    body = program.body
    imports = [
        (index, alias.name)
        for index, node in enumerate(body)
        if isinstance(node, ast.Import)
        for alias in node.names
    ]
    imported = {name for _index, name in imports}
    assert {"PIL", "PIL.Image", "pptx"} <= imported, f"image-smoke must import PIL, PIL.Image and pptx: {imported}"
    expected = ast.dump(ast.parse(_SMOKE_VERSION_EXPRESSION, mode="eval").body)
    floors: list[tuple[int, tuple[int, ...]]] = []
    for index, node in enumerate(body):
        if not (isinstance(node, ast.Assert) and isinstance(node.test, ast.Compare)):
            continue
        test = node.test
        if len(test.ops) != 1 or not isinstance(test.ops[0], ast.GtE) or ast.dump(test.left) != expected:
            continue
        bound = test.comparators[0]
        assert isinstance(bound, ast.Tuple) and all(
            isinstance(part, ast.Constant) and type(part.value) is int for part in bound.elts
        ), "image-smoke's pillow floor is not a literal tuple of integers"
        floors.append((index, tuple(part.value for part in bound.elts)))
    assert len(floors) == 1, "image-smoke must assert the pillow floor exactly once, as a top-level assert"
    position, value = floors[0]
    first_pil = min(index for index, name in imports if name == "PIL")
    assert first_pil < position, "image-smoke asserts the floor before importing PIL"
    guards = [index for index, node in enumerate(body) if _is_optimize_guard(node)]
    assert guards, "image-smoke must exit when python strips its asserts (sys.flags.optimize)"
    first_assert = min(index for index, node in enumerate(body) if isinstance(node, ast.Assert))
    assert min(guards) < first_assert, "image-smoke checks sys.flags.optimize after an assert"
    assert any(name == "sys" and index < min(guards) for index, name in imports), "image-smoke must import sys first"
    successes = [
        index
        for index, node in enumerate(body)
        if isinstance(node, ast.Expr)
        and isinstance(node.value, ast.Call)
        and _call_name(node.value.func) == "print"
        and [ast.literal_eval(argument) for argument in node.value.args] == [_SMOKE_SUCCESS]
    ]
    assert successes and min(successes) > position, "image-smoke prints success before asserting the floor"
    return value


def _release(version: Version) -> tuple[int, ...]:
    return (tuple(version.release) + (0, 0, 0))[:3]


# --------------------------------------------------------------------- tests


def test_the_manifest_list_is_every_manifest_in_the_repository() -> None:
    assert _discovered_manifests(ROOT) == set(MANIFESTS)


def test_the_repository_is_listed_through_git_when_it_is_a_work_tree() -> None:
    if not (ROOT / ".git").exists() or shutil.which("git") is None:
        pytest.skip("not a git work tree: discovery falls back to a filesystem walk")
    listed = _git_listed_files(ROOT)
    assert listed is not None and "requirements-api.txt" in listed
    assert not any(path.startswith((".venv/", ".cache/")) for path in listed)


def test_the_real_manifests_are_parsed_and_not_vacuous() -> None:
    parsed = {path: _manifest_declarations(ROOT, path) for path in MANIFESTS}
    assert sum(len(found) for found in parsed.values()) >= 60

    def names(path: str) -> set[str]:
        return {found.package for found in parsed[path]}

    assert {"fastapi", "uvicorn", "pillow", "pydantic", "httpx"} <= names("scr/gpu_modal/query_path_inference/requirements-generation.txt")
    assert "flagembedding" not in names("scr/gpu_modal/query_path_inference/requirements-generation.txt")
    assert 'pip install --no-cache-dir -r /tmp/requirements-generation.txt' in (
        ROOT / "scr/gpu_modal/query_path_inference/Dockerfile").read_text()
    assert {"http-message-signatures", "requests", "redis"} <= names("scr/shared/pyproject.toml")
    assert {"websockets", "redis"} <= names("bridge/setup.py")
    assert {"websockets"} <= names("bridge/pyproject.toml")
    assert {"flagembedding", "torch"} <= names("scr/pyproject.toml")
    assert {"huggingface-hub", "torch", "pillow"} <= names("scr/gpu_modal/prepare2_modal.py")


def test_every_declared_pillow_meets_the_security_floor() -> None:
    below = {(path, package) for path, package, _spec in violations(ROOT)}
    assert below == set(DEFERRED_BELOW_FLOOR), sorted(violations(ROOT))


def test_the_required_manifests_declare_pillow_exactly_once() -> None:
    counts = declaration_counts(ROOT)
    assert counts and all(count == 1 for count in counts.values()), counts
    for path in REQUIRED_DECLARATIONS:
        for found in _manifest_declarations(ROOT, path):
            if found.package in SECURITY_FLOORS:
                lower = floor(found.specifier)
                assert lower is not None and lower >= SECURITY_FLOORS[found.package], (path, str(found.specifier))


def test_every_deferral_is_still_needed() -> None:
    for (path, package), reason in DEFERRED_BELOW_FLOOR.items():
        assert path in MANIFESTS and path not in REQUIRED_DECLARATIONS, path
        assert reason.startswith("MVP-"), reason
        floors = [floor(found.specifier) for found in _manifest_declarations(ROOT, path) if found.package == package]
        assert floors, f"{path} no longer declares {package}; remove the deferral"
        assert any(
            found is None or found < SECURITY_FLOORS[package] for found in floors
        ), f"{path} now meets the {package} floor; remove the deferral"


def test_the_installed_pillow_meets_the_floor() -> None:
    import PIL
    import PIL.Image  # noqa: F401  (the decoder module, not only the package)

    installed = Version(importlib.metadata.version("pillow"))
    assert installed >= SECURITY_FLOORS["pillow"], installed
    assert Version(PIL.__version__) == installed, (PIL.__version__, str(installed))


def test_image_smoke_asserts_the_same_floor() -> None:
    makefile = (ROOT / "Makefile").read_text(encoding="utf-8")
    assert _smoke_floor(makefile) == _release(SECURITY_FLOORS["pillow"])


_FLAGGED = [
    ("requirements", "pillow>=10,<12\n"),
    ("requirements", "pillow\n"),
    ("requirements", "Pillow==12.2.0\n"),
    ("requirements", "pillow<13\n"),
    ("requirements", "pillow!=11.3.0\n"),
    ("requirements", "pillow~=12.2\n"),
    ("requirements", "pillow>12.2.0\n"),
    ("requirements", "pillow==12.*\n"),
    ("requirements", "pillow @ https://example.invalid/pillow-12.3.0.tar.gz\n"),
    ("requirements", "fastapi>=0.115\n  pillow>=12.3.0,<13  # ok\nPillow>=11,<12\n"),
    ("requirements", 'pillow<12 ; python_version < "3.0"\n'),
    ("dockerfile", 'RUN pip install --no-cache-dir "fastapi>=0.115" "pillow>=10,<12"\n'),
    (
        "dockerfile",
        'FROM python:3.12-slim\nRUN apt-get update \\\n    && pip install --no-cache-dir \\\n'
        '       "fastapi>=0.115" \\\n       "pillow>=10,<12"\n',
    ),
    (
        "dockerfile",
        'RUN pip install fastapi \\\n# a comment Docker drops\n    "pillow<13"\n',
    ),
    ("dockerfile", "RUN python -m pip install pillow\n"),
    ("dockerfile", "RUN pip install pillow>=12.3.0\n"),  # unquoted: the shell redirects >=
    ("dockerfile", 'RUN ["pip", "install", "pillow==11.3.0"]\n'),
    ("dockerfile", 'RUN sh -c "pip install pillow==11.3.0"\n'),
    ("dockerfile", 'RUN ["sh", "-c", "pip install pillow==11.3.0"]\n'),
    ("dockerfile", "RUN set -eux; /bin/bash -o pipefail -ec 'pip install --no-cache-dir pillow==11.3.0'\n"),
    ("dockerfile", "RUN [ -f /etc/x ] && pip install pillow\n"),  # not JSON: shell form
    ("pyproject", '[project]\nname = "x"\ndependencies = ["pillow>=10,<12"]\n'),
    ("pyproject", '[project]\nname = "x"\n[project.optional-dependencies]\nimg = ["Pillow"]\n'),
    ("pyproject", '[build-system]\nrequires = ["pillow<12"]\n'),
    ("pyproject", '[dependency-groups]\ndev = ["pillow==11.3.0", {include-group = "x"}]\n'),
    ("setup.py", 'from setuptools import setup\nsetup(name="x", install_requires=["pillow>=10,<12"])\n'),
    ("setup.py", 'from setuptools import setup\nsetup(name="x", extras_require={"img": ["pillow"]})\n'),
    ("python-image", 'import modal\nimage = modal.Image.debian_slim().pip_install("fastapi", "pillow")\n'),
    ("python-image", 'import modal\nPKGS = ("pillow<12",)\nimage = modal.Image.debian_slim().pip_install(*PKGS)\n'),
    ("python-image", 'import modal\nimage = modal.Image.debian_slim().run_commands("pip install pillow==11.3.0")\n'),
    ("python-image", 'import modal\nimage = modal.Image.debian_slim().dockerfile_commands(["RUN pip install pillow"])\n'),
    # Locations: a wheel, an sdist, an editable or VCS reference names pillow
    # but states no lower bound (review round 2, 2026-10-12).
    ("requirements", "https://files.pythonhosted.org/packages/00/00/pillow-11.3.0-cp312-cp312-manylinux_2_28_x86_64.whl\n"),
    ("requirements", "./wheels/pillow-11.3.0-cp312-cp312-manylinux_2_28_x86_64.whl\n"),
    ("requirements", "pillow-11.3.0-cp312-cp312-manylinux_2_28_x86_64.whl\n"),
    ("requirements", "https://example.invalid/pillow-12.3.0.tar.gz\n"),
    ("requirements", "-e git+https://github.com/python-pillow/Pillow@11.3.0#egg=pillow\n"),
    ("requirements", "--editable=git+https://example.invalid/vendored.git#egg=Pillow\n"),
    ("requirements", "git+https://github.com/python-pillow/Pillow@11.3.0\n"),
    ("dockerfile", "RUN pip install https://files.pythonhosted.org/packages/00/00/pillow-11.3.0-cp312-cp312-manylinux_2_28_x86_64.whl\n"),
    ("dockerfile", "RUN pip install --no-cache-dir /wheels/pillow-11.3.0-cp312-cp312-manylinux_2_28_x86_64.whl\n"),
    ("dockerfile", 'RUN pip install "pillow @ https://example.invalid/pillow-12.3.0.tar.gz"\n'),
    ("dockerfile", "RUN pip install -e git+https://github.com/python-pillow/Pillow@11.3.0#egg=pillow\n"),
    ("dockerfile", "RUN uv pip install --system /tmp/pillow-11.3.0-cp312-cp312-manylinux_2_28_x86_64.whl\n"),
    ("python-image", 'import modal\nimage = modal.Image.debian_slim().pip_install("/wheels/pillow-11.3.0-cp312-cp312-manylinux_2_28_x86_64.whl")\n'),
    ("python-image", 'import modal\nimage = modal.Image.debian_slim().run_commands("pip install /wheels/pillow-11.3.0-cp312-cp312-manylinux_2_28_x86_64.whl")\n'),
]

_ACCEPTED = [
    ("requirements", "pillow>=12.3.0,<13\n"),
    ("requirements", "pillow==12.3.0\n"),
    ("requirements", "pillow~=12.3\n"),
    ("requirements", "pillow[foo]>=12.3.0\n"),
    ("requirements", 'pillow>=12.3.0 ; python_version >= "3.12"\n'),
    ("requirements", "pillow==12.3.0 --hash=sha256:" + "0" * 64 + "\n"),
    ("requirements", "# pillow>=10,<12\n"),
    ("requirements", "fastapi>=0.115  # pillow>=10,<12 mentioned in a comment\n"),
    ("requirements", "-r ../requirements-api.txt\n"),
    ("requirements", "--requirement=requirements-api.txt\n-c constraints.txt\n"),
    ("requirements", "-e .\n--index-url https://example.invalid/simple\n"),
    ("requirements", "https://example.invalid/fastapi-0.115.0-py3-none-any.whl\n"),
    ("dockerfile", "RUN pip install -r/tmp/requirements.txt -c /tmp/constraints.txt /tmp/raven-service-auth\n"),
    ("dockerfile", "RUN pip install --requirement=/tmp/requirements.txt -e /tmp/pkg\n"),
    ("dockerfile", 'RUN pip install --no-cache-dir "pillow>=12.3.0,<13"\n'),
    ("dockerfile", "RUN pip install --no-cache-dir -r /tmp/requirements.txt /tmp/pkg \\\n    && useradd x\n"),
    ("dockerfile", '# RUN pip install "pillow>=10,<12"\nRUN echo pillow\n'),
    ("dockerfile", 'RUN sh -c "pip install pillow==12.3.0"\n'),
    ("dockerfile", "RUN [ -f /etc/x ] && echo pillow\n"),
    ("dockerfile", "RUN apt-get install -y bash && echo sh -c\n"),
    ("pyproject", '[project]\nname = "x"\ndependencies = ["pillow>=12.3.0,<13"]\n'),
    ("pyproject", '[project]\nname = "x"\ndependencies = []\n[tool.bench]\nfrappe-dependencies = { frappe = ">=16" }\n'),
    ("setup.py", 'from setuptools import setup\nsetup(name="x", install_requires=["pillow>=12.3.0"])\n'),
    ("python-image", 'import modal\nimage = modal.Image.debian_slim().pip_install("pillow>=12.3.0,<13")\n'),
]

_PLANTED_NAMES = {
    "requirements": "requirements-planted.txt",
    "dockerfile": "planted.Dockerfile",
    "pyproject": "pyproject.toml",
    "setup.py": "setup.py",
    "python-image": "planted_image.py",
}


@pytest.mark.parametrize(
    ("kind", "text", "flagged"),
    [(kind, text, True) for kind, text in _FLAGGED] + [(kind, text, False) for kind, text in _ACCEPTED],
)
def test_the_scanner_flags_and_accepts(tmp_path: Path, kind: str, text: str, flagged: bool) -> None:
    name = _PLANTED_NAMES[kind]
    assert manifest_kind(name) == kind
    (tmp_path / name).write_text(text, encoding="utf-8")
    found = violations(tmp_path, frozenset({name}))
    assert bool(found) is flagged, (text, found)
    if flagged:
        assert {(path, package) for path, package, _spec in found} == {(name, "pillow")}


@pytest.mark.parametrize(
    ("name", "text", "message"),
    [
        ("requirements-bad.txt", "pillow>=>12\n", "unparseable requirement"),
        ("setup.py", "from setuptools import setup\nsetup(**{'install_requires': ['pillow']})\n", "cannot be read"),
        ("setup.py", "from setuptools import setup\nsetup(install_requires=REQS)\n", "not a literal list"),
        ("setup.py", "print('no setup here')\n", "calls no setup"),
        ("pyproject.toml", '[project]\nname = "x"\ndynamic = ["dependencies"]\n', "dynamic"),
        ("pyproject.toml", '[project]\nname = "x"\ndependencies = "pillow"\n', "not a list"),
        ("image.py", "import modal\nimage = modal.Image.debian_slim().pip_install(*packages())\n", "cannot resolve"),
        ("image.py", "import modal\nimage = modal.Image.debian_slim().pip_install(PKG)\n", "cannot resolve"),
        ("image.py", "import modal\nimage = modal.Image.debian_slim().pip_install_from_requirements('r.txt')\n", "not read"),
        ("image.py", "import modal\nimage = modal.Image.debian_slim().micromamba_install('pillow')\n", "not read"),
        ("image.py", "import modal\nimage = modal.Image.debian_slim().pip_install(*MISSING)\n", "no top-level MISSING"),
        ("requirements-bad.txt", "-r pins/base.txt\n", "never reads it"),
        ("requirements-bad.txt", "--constraint=pins.txt\n", "never reads it"),
        ("planted.Dockerfile", "RUN pip install -r /tmp/pins/base.txt\n", "never reads it"),
        ("planted.Dockerfile", "RUN pip install -c$CONSTRAINTS fastapi\n", "never reads it"),
        ("planted.Dockerfile", "RUN uv add pillow==11.3.0\n", "does not read"),
        ("planted.Dockerfile", "RUN conda install -y pillow=11.3.0\n", "does not read"),
        ("planted.Dockerfile", "RUN apt-get update && micromamba install -y pillow\n", "does not read"),
        ("planted.Dockerfile", "RUN easy_install pillow\n", "does not read"),
        ("planted.Dockerfile", 'RUN sh -c "poetry add pillow"\n', "does not read"),
        ("image.py", "import modal\nimage = modal.Image.debian_slim().run_commands('uv add pillow')\n", "does not read"),
    ],
)
def test_an_unreadable_manifest_fails_loudly(tmp_path: Path, name: str, text: str, message: str) -> None:
    (tmp_path / name).write_text(text, encoding="utf-8")
    with pytest.raises(ValueError, match=message):
        violations(tmp_path, frozenset({name}))


def test_a_modal_image_resolves_constants_from_the_module_it_imports(tmp_path: Path) -> None:
    package = tmp_path / "scr" / "gpu"
    package.mkdir(parents=True)
    (package / "core.py").write_text('PKGS = ("torch", "pillow")\nSAFE = ("pillow>=12.3.0",)\n', encoding="utf-8")
    image = "scr/gpu/image_def.py"
    (tmp_path / image).write_text(
        "import modal\nfrom . import core as c\nimage = modal.Image.debian_slim().pip_install(*c.PKGS)\n",
        encoding="utf-8",
    )
    assert {(path, package) for path, package, _spec in violations(tmp_path, frozenset({image}))} == {
        (image, "pillow")
    }
    _found, modules = _python_image(tmp_path, image)
    assert modules == {"scr/gpu/core.py"}
    (tmp_path / image).write_text(
        "import modal\nfrom scr.gpu import core\nimage = modal.Image.debian_slim().pip_install(*core.SAFE)\n",
        encoding="utf-8",
    )
    assert violations(tmp_path, frozenset({image})) == set()


def _copy_real_manifests(target: Path) -> None:
    sources = set(MANIFESTS)
    for path in MANIFESTS:
        if manifest_kind(path) == "python-image":
            sources |= _python_image(ROOT, path)[1]
    for path in sources:
        destination = target / path
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(ROOT / path, destination)


def test_planting_a_vulnerable_pin_in_a_copy_of_the_real_manifests_fails(tmp_path: Path) -> None:
    _copy_real_manifests(tmp_path)
    assert {(p, k) for p, k, _s in violations(tmp_path)} == set(DEFERRED_BELOW_FLOOR)
    assert all(count == 1 for count in declaration_counts(tmp_path).values())

    api = tmp_path / "requirements-api.txt"
    original = api.read_text(encoding="utf-8")
    assert original.count("pillow>=12.3.0,<13\n") == 1

    def count_after(replacement: str) -> int:
        api.write_text(original.replace("pillow>=12.3.0,<13\n", replacement), encoding="utf-8")
        return declaration_counts(tmp_path)[("requirements-api.txt", "pillow")]

    # Mutation 1: the old, vulnerable range comes back.
    api.write_text(original.replace("pillow>=12.3.0,<13\n", "pillow>=10,<12\n"), encoding="utf-8")
    planted = {(p, k) for p, k, _s in violations(tmp_path)}
    assert planted == set(DEFERRED_BELOW_FLOOR) | {("requirements-api.txt", "pillow")}

    # Mutation 2: the declaration disappears (python-pptx would pull pillow unbounded).
    assert count_after("") == 0
    assert {(p, k) for p, k, _s in violations(tmp_path)} == set(DEFERRED_BELOW_FLOOR)

    # Mutation 3: a duplicate declaration.
    api.write_text(original + "Pillow>=12.3.0\n", encoding="utf-8")
    assert declaration_counts(tmp_path)[("requirements-api.txt", "pillow")] == 2

    # Mutation 5: a marker that is false on a target is the same as no line,
    # although the floor itself is met.
    assert count_after('pillow>=12.3.0,<13; python_version < "3.0"\n') == 0
    assert count_after('pillow>=12.3.0,<13; sys_platform == "darwin"\n') == 0
    assert count_after('pillow>=12.3.0,<13; platform_machine == "x86_64"\n') == 0
    assert {(p, k) for p, k, _s in violations(tmp_path)} == set(DEFERRED_BELOW_FLOOR)
    assert count_after('pillow>=12.3.0,<13; python_version >= "3.12"\n') == 1

    # Mutation 7 (review round 2): a direct wheel location downgrades pillow in
    # the API image after its requirements install, and a URL line in the
    # requirements file does the same.
    api.write_text(original, encoding="utf-8")
    dockerfile = tmp_path / "infrastructure/raven_isolated/api.Dockerfile"
    dockerfile_text = dockerfile.read_text(encoding="utf-8")
    dockerfile.write_text(
        dockerfile_text + "RUN pip install --no-cache-dir /wheels/pillow-11.3.0-cp312-cp312-manylinux_2_28_x86_64.whl\n",
        encoding="utf-8",
    )
    assert ("infrastructure/raven_isolated/api.Dockerfile", "pillow") in {(p, k) for p, k, _s in violations(tmp_path)}
    dockerfile.write_text(dockerfile_text, encoding="utf-8")
    api.write_text(original + "https://files.pythonhosted.org/packages/00/00/pillow-11.3.0-cp312-cp312-manylinux_2_28_x86_64.whl\n", encoding="utf-8")
    assert ("requirements-api.txt", "pillow") in {(p, k) for p, k, _s in violations(tmp_path)}

    # Mutation 8: an included file the guard never reads is a loud failure.
    api.write_text(original + "-r pins/base.txt\n", encoding="utf-8")
    with pytest.raises(ValueError, match="never reads it"):
        violations(tmp_path)
    api.write_text(original, encoding="utf-8")

    # Mutation 6: the Modal quantization image's bare pillow gains the floor,
    # so its deferral is reported as no longer needed.
    core = tmp_path / "scr/gpu_modal/prepare2.py"
    core_text = core.read_text(encoding="utf-8")
    assert core_text.count('"accelerate", "pillow")') == 1
    core.write_text(core_text.replace('"accelerate", "pillow")', '"accelerate", "pillow>=12.3.0")'), encoding="utf-8")
    assert ("scr/gpu_modal/prepare2_modal.py", "pillow") not in {(p, k) for p, k, _s in violations(tmp_path)}


_SMOKE_MUTATIONS = {
    # M3: the comparison survives as an expression statement, not an assert.
    "comparison without assert": ("; assert tuple(int(p)", "; tuple(int(p)"),
    # M9: the assert is short-circuited.
    "assert True or": ("; assert tuple(int(p)", "; assert True or tuple(int(p)"),
    # M4: pptx, the real consumer of pillow, is no longer imported.
    "pptx not imported": ("import PIL, PIL.Image, pptx;", "import PIL, PIL.Image;"),
    "asserts stripped by -O": ("--entrypoint python $(IMAGE) -c", "--entrypoint python $(IMAGE) -O -c"),
    "success printed first": (
        "import PIL, PIL.Image, pptx;",
        "print('offline_import_smoke_ok'); import PIL, PIL.Image, pptx;",
    ),
    "floor asserted twice": (
        ">= (12, 3, 0), PIL.__version__;",
        ">= (12, 3, 0), PIL.__version__; assert tuple(int(p) for p in PIL.__version__.split('.')[:3]) >= (1, 0, 0);",
    ),
    "assert ... or True": (">= (12, 3, 0), PIL.__version__;", ">= (12, 3, 0) or True, PIL.__version__;"),
    # An ENV PYTHONOPTIMIZE in the image would strip every assert unseen.
    "optimize guard removed": ("sys.flags.optimize and sys.exit(", "sys.flags.optimize and print("),
    "optimize guard short-circuited": ("sys.flags.optimize and sys.exit(", "False and sys.flags.optimize and sys.exit("),
    "optimize guard inverted": ("sys.flags.optimize and sys.exit(", "not sys.flags.optimize and sys.exit("),
}


@pytest.mark.parametrize("mutation", sorted(_SMOKE_MUTATIONS))
def test_a_weakened_image_smoke_fails(mutation: str) -> None:
    makefile = (ROOT / "Makefile").read_text(encoding="utf-8")
    old, new = _SMOKE_MUTATIONS[mutation]
    assert makefile.count(old) == 1, mutation
    with pytest.raises(AssertionError):
        _smoke_floor(makefile.replace(old, new))


def test_an_optimize_guard_after_the_first_assert_fails() -> None:
    makefile = (ROOT / "Makefile").read_text(encoding="utf-8")
    guard = "sys.flags.optimize and sys.exit('image-smoke: python strips asserts here'); "
    assert makefile.count(guard) == 1
    moved = makefile.replace(guard, "").replace("print('offline_import_smoke_ok')", guard + "print('offline_import_smoke_ok')")
    with pytest.raises(AssertionError, match="after an assert"):
        _smoke_floor(moved)


@pytest.mark.parametrize("strip", [["-O"], ["-OO"], ["env:PYTHONOPTIMIZE=1"]])
def test_the_image_smoke_program_exits_when_python_strips_its_asserts(strip: list[str]) -> None:
    # The real program's guard and floor assert, run without the image: under
    # -O the floor assert below would pass silently; the guard must stop first.
    program = ast.parse(_smoke_program((ROOT / "Makefile").read_text(encoding="utf-8")))
    guard = next(node for node in program.body if _is_optimize_guard(node))
    script = "import sys\n" + ast.unparse(guard) + "\nassert False, 'unreachable'\nprint('offline_import_smoke_ok')\n"
    environment = {key: value for key, value in os.environ.items() if key != "PYTHONOPTIMIZE"}
    flags = [flag for flag in strip if not flag.startswith("env:")]
    stripping = dict(environment)
    for flag in strip:
        if flag.startswith("env:"):
            key, value = flag[4:].split("=", 1)
            stripping[key] = value
    stripped = subprocess.run(
        [sys.executable, *flags, "-c", script], capture_output=True, text=True, env=stripping, check=False
    )
    assert stripped.returncode != 0 and "offline_import_smoke_ok" not in stripped.stdout, stripped
    assert "strips asserts" in stripped.stderr
    plain = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True, env=environment, check=False)
    assert plain.returncode != 0 and "unreachable" in plain.stderr  # unstripped, the assert itself runs


def test_a_drifted_image_smoke_floor_is_seen() -> None:
    makefile = (ROOT / "Makefile").read_text(encoding="utf-8")
    drifted = makefile.replace(">= (12, 3, 0)", ">= (12, 2, 0)")
    assert drifted != makefile
    assert _smoke_floor(drifted) == (12, 2, 0) != _release(SECURITY_FLOORS["pillow"])


def test_a_new_manifest_is_discovered(tmp_path: Path) -> None:
    _copy_real_manifests(tmp_path)
    planted = {
        "tools/x/requirements-new.txt": "pillow\n",
        "tools/x/constraints.txt": "pillow==11.3.0\n",
        "tools/x/worker.Dockerfile": "FROM scratch\n",
        "tools/x/Dockerfile.gpu": "FROM scratch\n",
        "tools/x/Containerfile": "FROM scratch\n",
        "tools/x/pyproject.toml": "[project]\nname = 'x'\n",
        "tools/x/setup.py": "from setuptools import setup\nsetup()\n",
        "scr/x/image_def.py": "import modal\nimage = modal.Image.debian_slim().run_commands('true')\n",
        ".github/x/requirements.txt": "pillow\n",
        ".devcontainer/Dockerfile": "FROM scratch\n",
    }
    ignored = {
        "tools/x/Dockerfile.dockerignore": "*\n",
        "tools/x/notes.py": "print('no image here')\n",
        "test/x/image_def.py": "import modal\nimage = modal.Image.debian_slim().pip_install('pillow')\n",
        ".venv/lib/requirements.txt": "pillow\n",
        ".cache/x/Dockerfile": "FROM scratch\n",
        "build/lib/requirements.txt": "pillow\n",
    }
    for path, text in {**planted, **ignored}.items():
        (tmp_path / path).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / path).write_text(text, encoding="utf-8")
    assert _git_listed_files(tmp_path) is None
    assert _discovered_manifests(tmp_path) == set(MANIFESTS) | set(planted)


def test_discovery_skips_what_git_ignores_and_keeps_untracked_files(tmp_path: Path) -> None:
    git = shutil.which("git")
    if git is None:
        pytest.skip("git is not installed; the filesystem fallback is covered above")
    subprocess.run([git, "init", "-q", str(tmp_path)], check=True, capture_output=True)
    files = {
        ".gitignore": "venv/\nbuild/\n",
        "venv/lib/site-packages/foo/requirements.txt": "pillow\n",
        "build/Dockerfile": "FROM scratch\n",
        "tools/requirements-new.txt": "pillow\n",
        ".github/requirements-ci.txt": "pillow\n",
    }
    for path, text in files.items():
        (tmp_path / path).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / path).write_text(text, encoding="utf-8")
    assert _git_listed_files(tmp_path) is not None
    assert _discovered_manifests(tmp_path) == {"tools/requirements-new.txt", ".github/requirements-ci.txt"}
