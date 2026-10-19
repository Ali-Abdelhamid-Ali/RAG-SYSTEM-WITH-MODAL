"""Exercise setuptools MANIFEST rules without building or installing a package."""
from pathlib import Path

from setuptools._distutils.filelist import FileList

BASE = Path(__file__).resolve().parents[1]
NOTICE = "tests/fixtures/native_feedback_sources/ATTRIBUTION.ar.md"

def selected(template, allfiles=None):
    files = FileList()
    files.set_allfiles([NOTICE, "tests/fixtures/native_feedback_sources/unreviewed.md"] if allfiles is None else allfiles)
    for line in template.splitlines():
        if line.strip() and not line.lstrip().startswith("#"):
            files.process_template_line(line)
    return files.files

def test_sdist_includes_exact_native_feedback_notice_without_widening_nested_markdown():
    template = (BASE / "MANIFEST.in").read_text()
    assert selected(template) == [NOTICE]
    without_notice = "\n".join(line for line in template.splitlines() if line != "include " + NOTICE)
    assert selected(without_notice) == []


def test_manifest_covers_all_actual_public_runtime_assets_without_widening():
    template = (BASE / "MANIFEST.in").read_text()
    public = BASE / "raven_chat_bridge/public"
    runtime = {path.relative_to(BASE).as_posix() for path in public.rglob("*") if path.is_file()}
    css = "raven_chat_bridge/public/js/library_panel.css"
    assert css in runtime
    unreviewed = {
        "raven_chat_bridge/public/js/notes.md",
        "tests/fixtures/native_feedback_sources/unreviewed.md",
    }
    assert set(selected(template, sorted(runtime | unreviewed | {NOTICE}))) == runtime | {NOTICE}


def test_manifest_includes_export_contracts_without_backend_or_secrets():
    template = (BASE / "MANIFEST.in").read_text()
    allowed = {"contracts/assistant_v2/control.json", "raven_chat_bridge/doctype/assistant/assistant.json"}
    forbidden = {"scr/main.py", "infrastructure/production/compose.yml", ".env.production", "contracts/.env"}
    assert set(selected(template, sorted(allowed | forbidden))) == allowed
