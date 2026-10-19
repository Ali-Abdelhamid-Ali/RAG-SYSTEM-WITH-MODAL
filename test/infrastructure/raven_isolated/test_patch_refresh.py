"""Exercise staged patch refresh, idempotence and failure preservation."""
from pathlib import Path
import subprocess

ROOT = Path(__file__).resolve().parents[3]
HELPER = ROOT / "infrastructure/raven_frontend/refresh_raven_patch_tree.sh"


def run(*args, **kwargs):
    return subprocess.run(args, text=True, capture_output=True, check=True, **kwargs)


def test_refresh_keeps_old_tree_skips_unchanged_and_does_not_publish_failure(tmp_path):
    source = tmp_path / "source"
    source.mkdir()
    run("git", "init", "-q", str(source))
    (source / "view.txt").write_text("base\n")
    run("git", "-C", str(source), "add", ".")
    run("git", "-C", str(source), "-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "-qm", "base")
    revision = run("git", "-C", str(source), "rev-parse", "HEAD").stdout.strip()
    installer = tmp_path / "apply.sh"
    installer.write_text('#!/bin/sh\nset -eu\nprintf patched > "$1/view.txt"\n')
    patches = tmp_path / "patches"
    patches.mkdir()
    patch = patches / "0001.patch"
    patch.write_text("first")
    app = tmp_path / "runtime"
    app.mkdir()
    (app / "view.txt").write_text("old runtime")
    nested = app / "apps/web/node_modules"
    nested.mkdir(parents=True)
    (nested / "dependency.js").write_text("preserve nested workspace dependency")
    marker = tmp_path / "marker"
    args = ("bash", str(HELPER), str(source), str(app), str(installer), revision, str(marker))
    first = run(*args).stdout
    assert (app / "view.txt").read_text() == "patched"
    assert (app / "apps/web/node_modules/dependency.js").is_file()
    backups = list(tmp_path.glob(".raven-before-refresh.*"))
    assert len(backups) == 1 and (backups[0] / "view.txt").read_text() == "old runtime"
    assert run(*args).stdout == first
    assert len(list(tmp_path.glob(".raven-before-refresh.*"))) == 1
    patch.write_text("second")
    assert run(*args).stdout != first
    stable = marker.read_text()
    installer.write_text('#!/bin/sh\nexit 1\n')
    failed = subprocess.run(args, capture_output=True)
    assert failed.returncode != 0
    assert marker.read_text() == stable
    assert (app / "view.txt").read_text() == "patched"
    assert not list(tmp_path.glob(".raven-patch-stage.*"))
