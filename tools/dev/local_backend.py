"""Run the whole backend on this machine, with no Raven and no Frappe.

The owner's request of 2026-11-01: open the API from Scalar, upload files,
watch the chunks and ask questions against the real Modal models, before any
Raven work.  The infrastructure (MariaDB, Redis, Qdrant, the model gateway)
runs in Docker from ``infrastructure/local_backend/compose.yml``; the API, the
dispatcher and the library worker run on the host from ``.venv``.

Identity comes from ``LIBRARY_IDENTITY_SOURCE=dev_static``
(``scr/integrations/dev_identity.py``) and requests authenticate with the
development service-auth mode: one bearer token plus the ``X-Chat-Owner``
header naming a user of the identity file.  Both are refused outside
development.

USAGE (each long-running command in its own terminal)::

    python tools/dev/local_backend.py init        # secrets + identity file, once
    python tools/dev/local_backend.py up          # Docker infrastructure
    python tools/dev/local_backend.py migrate     # alembic + Qdrant collections
    python tools/dev/local_backend.py seed        # test LMS courses, chapters and lessons
    python tools/dev/local_backend.py bind-lesson --resource <id> --lesson <name>
    python tools/dev/local_backend.py api         # http://127.0.0.1:18080/scalar
    python tools/dev/local_backend.py dispatcher
    python tools/dev/local_backend.py worker
    python tools/dev/local_backend.py token       # the bearer for Scalar
    python tools/dev/local_backend.py token --user student01@example.com  # /v1/assistant bearer
    python tools/dev/local_backend.py down

Secrets live in ``infrastructure/local_backend/.local.runtime.env`` (mode
0600, gitignored); only ``token`` prints one, on request.
"""

from __future__ import annotations

import argparse
import os
import secrets
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
STACK = ROOT / "infrastructure/local_backend"
COMPOSE = STACK / "compose.yml"
SECRETS_FILE = STACK / ".local.runtime.env"
IDENTITY_EXAMPLE = STACK / "dev-identities.example.json"
SEED_EXAMPLE = STACK / "seed-courses.example.json"
STATE_DIR = ROOT / ".cache/local-backend"
IDENTITY_FILE = STATE_DIR / "dev-identities.json"
SEED_FILE = STATE_DIR / "seed-courses.json"
ORIGINALS_DIR = STATE_DIR / "originals"
PLACEHOLDER_KEYS_DIR = STATE_DIR / "frappe-rest-unused"
PYTHON = ROOT / ".venv/bin/python"
# LangSmith tracing (infrastructure/raven_isolated/LANGSMITH.md): the operator's
# own mode-0600 file, shared with the isolated stack.  Optional; never printed.
TRACE_FILE = ROOT / "infrastructure/raven_isolated/.langsmith.runtime.env"
TRACE_KEY_FILE = ROOT / ".cache/langsmith/trace-pseudonym-key"
TRACE_PREFIXES = ("RAG_TRACE_", "LANGSMITH_")
# Auto-tracing would bypass the redaction boundary; the services refuse it.
TRACE_FORBIDDEN = frozenset({"LANGSMITH_TRACING", "LANGSMITH_TRACING_V2"})

API_HOST = "127.0.0.1"
API_PORT = 18080
DB_PORT = 23306
REDIS_PORT = 26379
QDRANT_PORT = 26333
GATEWAY_PORT = 28000
SITE = "raven.localhost"

SECRET_NAMES = (
    "LOCAL_DB_ROOT_PASSWORD",
    "LOCAL_DB_PASSWORD",
    "LOCAL_GATEWAY_API_KEY",
    "LOCAL_DEV_TOKEN",
    "LOCAL_CURSOR_SECRET",
)

# The isolated stack's hybrid query policy (library.hybrid.policy.activate.compose.yml).
LIBRARY_POLICY = {
    "RAVEN_LIBRARY_HYBRID_ENABLED": "true",
    "RAVEN_LIBRARY_INGEST_INDEX_PROFILE": "hybrid-v1",
    "RAVEN_LIBRARY_RERANK_ENABLED": "true",
    "RAVEN_LIBRARY_RERANK_TIMEOUT_SECONDS": "20",
    "RAVEN_LIBRARY_DENSE_CALIBRATION_ENABLED": "false",
    "RAVEN_LIBRARY_RERANK_CANDIDATES": "20",
    "RAVEN_LIBRARY_DIVERSITY_ENABLED": "false",
}


# Room for the owner's whole test book (Anatomy and Physiology 2e: 476 MB,
# 1347 pages, about 3.3 million characters).  Local only: the deployed
# defaults stay 50 MiB, 500 pages and 2 million characters (scr/helper).
LOCAL_DOCUMENT_LIMITS = {
    "MAX_UPLOAD_BYTES": str(600 * 1024 * 1024),
    "MAX_PDF_PAGES": "1500",
    "MAX_EXTRACTED_CHARACTERS": "4000000",
    # About 1650 chunks: the span manifest outgrows the 4 MiB default.
    "MAX_EXTRACTION_MANIFEST_CHARACTERS": str(32 * 1024 * 1024),
    "INGESTION_TIMEOUT_SECONDS": "1800",
}


class LocalBackendError(RuntimeError):
    pass


def read_secrets() -> dict[str, str]:
    if not SECRETS_FILE.is_file():
        raise LocalBackendError("run `python tools/dev/local_backend.py init` first")
    values: dict[str, str] = {}
    for line in SECRETS_FILE.read_text(encoding="utf-8").splitlines():
        name, sep, value = line.partition("=")
        if sep and name in SECRET_NAMES:
            values[name] = value
    missing = [name for name in SECRET_NAMES if not values.get(name)]
    if missing:
        raise LocalBackendError(f"{SECRETS_FILE.name} lacks {', '.join(missing)}; delete it and run init again")
    return values


def app_environment(values: dict[str, str]) -> dict[str, str]:
    """Every setting the three host processes read; nothing from the repo ``.env``."""

    # The REST adapter family needs a Frappe address to start; with
    # dev_static identity and no inbox nothing ever calls it.
    placeholder_keys = PLACEHOLDER_KEYS_DIR
    return {
        "PYTHON_DOTENV_DISABLED": "1",
        "DATABASE_CONNECTION_MODE": "local_ssh",  # a loopback URL is the local_ssh shape
        "DATABASE_URL": f"mysql+pymysql://rag:{values['LOCAL_DB_PASSWORD']}@127.0.0.1:{DB_PORT}/rag_local",
        "RAVEN_CHAT_SITE": SITE,
        "RAVEN_CHAT_CURSOR_SECRET": values["LOCAL_CURSOR_SECRET"],
        "RAVEN_CHAT_SERVICE_TOKEN": values["LOCAL_DEV_TOKEN"],
        "ANALYTICS_ADMIN_TOKEN": values["LOCAL_DEV_TOKEN"],
        "RAVEN_CHAT_REDIS_URL": f"redis://127.0.0.1:{REDIS_PORT}/2",
        "RAVEN_NATIVE_PERSISTENCE_ENABLED": "true",
        "RAVEN_CHAT_ENABLE_LOCAL_ANONYMOUS": "0",
        "RAVEN_SERVICE_AUTH_MODE": "development",
        "RAVEN_SERVICE_AUTH_ENVIRONMENT": "development",
        "RAVEN_INTEGRATION_MODE": "rest",
        "FRAPPE_REST_BASE_URL": "http://frappe.invalid",
        "FRAPPE_REST_ASSISTANT_USER": "assistant@example.invalid",
        "FRAPPE_REST_ASSISTANT_KEY_FILE": str(placeholder_keys / "assistant.key"),
        "FRAPPE_REST_SERVICE_KEY_FILE": str(placeholder_keys / "service.key"),
        "LIBRARY_IDENTITY_SOURCE": "dev_static",
        "LIBRARY_DEV_IDENTITY_FILE": str(IDENTITY_FILE),
        "LEGACY_BRIDGE_ROUTES_ENABLED": "false",
        "RAVEN_STREAM_ENABLED": "false",
        # /v1/assistant/* is how a question is asked without Raven; its bearer
        # is ``<token>:<user>`` (``token --user``).
        "ASSISTANT_MOBILE_API_ENABLED": "true",
        # LOCAL_MOBILE_TOKEN_SITE=https://<site>: the bearer is a real mobile
        # token checked against that site instead (enrolments stay in the file).
        "ASSISTANT_MOBILE_DEV_TOKEN_SITE": os.environ.get("LOCAL_MOBILE_TOKEN_SITE", ""),
        "MODEL_GATEWAY_URL": f"http://127.0.0.1:{GATEWAY_PORT}",
        "MODEL_GATEWAY_API_KEY": values["LOCAL_GATEWAY_API_KEY"],
        "MEDMO_SERVED_MODEL_NAME": "medmo-8b-fp8",
        "RAG_LIBRARY_ENABLED": "true",
        "RAVEN_LIBRARY_ORIGINAL_ROOT": str(ORIGINALS_DIR),
        "RAVEN_LIBRARY_QDRANT_URL": f"http://127.0.0.1:{QDRANT_PORT}",
        "RAVEN_LIBRARY_MANUAL_UPLOAD_ENABLED": "true",
        "RAVEN_LIBRARY_JOB_POLL_SECONDS": "1",
        "RAVEN_LMS_SYNC_ENABLED": "false",
        # Inherited RAVEN_* variables are stripped, so the prompt system is
        # chosen with LOCAL_PROMPT_SYSTEM (v9 or v10; default v9).
        "RAVEN_PROMPT_SYSTEM": os.environ.get("LOCAL_PROMPT_SYSTEM", "v9"),
        **LIBRARY_POLICY,
        **LOCAL_DOCUMENT_LIMITS,
    }


def trace_environment() -> dict[str, str]:
    """The tracing variables of ``TRACE_FILE``, with the key file at its host path; ``{}`` without it."""

    if not TRACE_FILE.is_file():
        return {}
    values: dict[str, str] = {}
    for line in TRACE_FILE.read_text(encoding="utf-8").splitlines():
        name, sep, value = line.strip().partition("=")
        if sep and name.startswith(TRACE_PREFIXES) and name not in TRACE_FORBIDDEN:
            values[name] = value.strip()
    if values.get("RAG_TRACE_EXPORT_ENABLED", "").lower() == "true":
        values["RAG_TRACE_PSEUDONYM_KEY_FILE"] = str(TRACE_KEY_FILE)
    return values


def _compose(*args: str, values: dict[str, str]) -> int:
    env = {**os.environ, **values}
    return subprocess.call(["docker", "compose", "-f", str(COMPOSE), *args], env=env, cwd=STACK)


def _run_app(argv: list[str], **extra: str) -> int:
    # Nothing inherited may configure the app or tracing: LangChain auto-tracing
    # would bypass the redaction boundary; tracing comes from TRACE_FILE only.
    inherited = ("RAVEN_", "FRAPPE_", "RAG_", "LANGSMITH_", "LANGCHAIN_")
    env = {key: value for key, value in os.environ.items() if not key.startswith(inherited)}
    env.update(app_environment(read_secrets()))
    env.update(trace_environment())
    env.update(extra)
    return subprocess.call([str(PYTHON), *argv], env=env, cwd=ROOT)


def _write_placeholder_keys() -> None:
    """Random, well-formed Frappe keys for an address that does not exist.

    The REST client loads its two key files at startup; locally they only
    have to parse.  They are not credentials for any server.
    """

    PLACEHOLDER_KEYS_DIR.mkdir(mode=0o700, parents=True, exist_ok=True)
    for name in ("assistant.key", "service.key"):
        path = PLACEHOLDER_KEYS_DIR / name
        if not path.exists():
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(f"{secrets.token_hex(8)}:{secrets.token_hex(8)}\n")


def cmd_init(_: argparse.Namespace) -> int:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    for directory in (ORIGINALS_DIR, ORIGINALS_DIR / "private", ORIGINALS_DIR / "academic"):
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    _write_placeholder_keys()
    if SECRETS_FILE.exists():
        print(f"kept {SECRETS_FILE.relative_to(ROOT)}")
    else:
        fd = os.open(SECRETS_FILE, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            for name in SECRET_NAMES:
                handle.write(f"{name}={secrets.token_urlsafe(32)}\n")
        print(f"wrote {SECRETS_FILE.relative_to(ROOT)} (mode 0600)")
    if IDENTITY_FILE.exists():
        print(f"kept {IDENTITY_FILE.relative_to(ROOT)}")
    else:
        shutil.copyfile(IDENTITY_EXAMPLE, IDENTITY_FILE)
        print(f"wrote {IDENTITY_FILE.relative_to(ROOT)}; edit it to add users and courses")
    if not SEED_FILE.exists():
        shutil.copyfile(SEED_EXAMPLE, SEED_FILE)
        print(f"wrote {SEED_FILE.relative_to(ROOT)}; edit it, then run `seed`")
    return 0


def cmd_up(_: argparse.Namespace) -> int:
    return _compose("up", "-d", "--build", "--wait", values=read_secrets())


def cmd_down(args: argparse.Namespace) -> int:
    return _compose("down", *(["-v"] if args.volumes else []), values=read_secrets())


def cmd_migrate(_: argparse.Namespace) -> int:
    # Revision 20261002 retires two empty legacy tables; a fresh database
    # crosses it, so the one-shot opt-in is set here only.
    status = _run_app(["-m", "alembic", "upgrade", "head"], RAVEN_LEGACY_PROJECTION_RETIRE="1")
    if status:
        return status
    return _run_app(["-m", "scr.stores.library.worker", "--provision-qdrant"])


def cmd_seed(_: argparse.Namespace) -> int:
    return _run_app(["-m", "tools.dev.local_seed", str(SEED_FILE)])


def cmd_bind_lesson(args: argparse.Namespace) -> int:
    return _run_app(["-m", "tools.dev.local_seed", "bind", args.resource, args.lesson])


def cmd_api(_: argparse.Namespace) -> int:
    return _run_app(["-m", "uvicorn", "scr.main:create_app", "--factory", "--host", API_HOST, "--port", str(API_PORT)])


def cmd_dispatcher(_: argparse.Namespace) -> int:
    return _run_app(["-m", "scr.integrations.raven_job_dispatcher"])


def cmd_worker(_: argparse.Namespace) -> int:
    return _run_app(["-m", "scr.integrations.lms_sync_app"])


def cmd_trace_status(_: argparse.Namespace) -> int:
    values = trace_environment()
    enabled = values.get("RAG_TRACE_EXPORT_ENABLED", "").lower() == "true"
    print(f"tracing: {'on' if enabled else 'off'}; project={values.get('LANGSMITH_PROJECT', '-')}; "
          f"mode={values.get('RAG_TRACE_REDACTION_MODE', '-')}; key file present={TRACE_KEY_FILE.is_file()}")
    return 0


def cmd_token(args: argparse.Namespace) -> int:
    token = read_secrets()["LOCAL_DEV_TOKEN"]
    # ``--user``: the /v1/assistant/* bearer, ``<token>:<user>``.
    print(f"{token}:{args.user}" if args.user else token)
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    commands = parser.add_subparsers(dest="command", required=True)
    for name, handler in (
        ("init", cmd_init), ("up", cmd_up), ("migrate", cmd_migrate), ("seed", cmd_seed), ("api", cmd_api),
        ("dispatcher", cmd_dispatcher), ("worker", cmd_worker), ("trace-status", cmd_trace_status),
    ):
        commands.add_parser(name).set_defaults(handler=handler)
    bind = commands.add_parser("bind-lesson", help="place an indexed resource in a seeded lesson (no re-embedding)")
    bind.add_argument("--resource", required=True)
    bind.add_argument("--lesson", required=True, help="the seeded lesson name")
    bind.set_defaults(handler=cmd_bind_lesson)
    token = commands.add_parser("token")
    token.add_argument("--user", help="print the /v1/assistant bearer for this user of the identity file")
    token.set_defaults(handler=cmd_token)
    down = commands.add_parser("down")
    down.add_argument("--volumes", action="store_true", help="also delete the database and Qdrant data")
    down.set_defaults(handler=cmd_down)
    args = parser.parse_args(argv)
    try:
        return args.handler(args)
    except LocalBackendError as error:
        print(f"local_backend: {error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
