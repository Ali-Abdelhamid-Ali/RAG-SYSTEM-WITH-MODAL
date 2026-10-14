"""Regress the Press Git-tree/Bench filesystem discovery mismatch."""
import os
import re
import shutil
import subprocess
import tarfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
PACKAGE = Path("infrastructure/frappe_raven_chat_bridge/raven_chat_bridge")


def git(root, *args):
    return subprocess.check_output(["git", "-C", str(root), *args], text=True).strip()


def tracked_children():
    entries = git(ROOT, "ls-tree", "--name-only", "HEAD", str(PACKAGE) + "/").splitlines()
    return {Path(name).relative_to(PACKAGE).parts[0] for name in entries}


def test_root_view_is_complete_relative_single_source():
    view = ROOT / "raven_chat_bridge"
    assert view.is_dir() and not view.is_symlink()
    assert {p.name for p in view.iterdir() if p.name != "__pycache__"} == tracked_children()
    for name in tracked_children():
        child = view / name
        assert child.is_symlink()
        assert not Path(os.readlink(child)).is_absolute()
        assert child.resolve(strict=True) == (ROOT / PACKAGE / name).resolve(strict=True)
        assert child.resolve().is_relative_to(ROOT)


def source_tree(tmp_path):
    repo = tmp_path / "source"
    repo.mkdir()
    shutil.copytree(ROOT / PACKAGE, repo / PACKAGE, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
    shutil.copytree(ROOT / "raven_chat_bridge", repo / "raven_chat_bridge", symlinks=True,
                    ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
    git(repo, "init", "--quiet")
    git(repo, "add", "--", str(PACKAGE), "raven_chat_bridge")
    return repo, git(repo, "write-tree")


def test_press_git_tree_sees_direct_hooks_and_patches(tmp_path):
    repo, tree = source_tree(tmp_path)
    # Press constructs directory nodes from recursive Git paths, without following
    # symlinks. The old single root symlink cannot satisfy this membership check.
    paths = git(repo, "ls-tree", "-r", "--name-only", tree).splitlines()
    children = {Path(p).name for p in paths if Path(p).parent == Path("raven_chat_bridge")}
    assert {"hooks.py", "patches.txt"} <= children
    # GitHub Contents returns an in-repository file symlink's target content;
    # source discovery extracts the literal title rather than importing hooks.
    content = (repo / "raven_chat_bridge/hooks.py").read_text()
    assert re.search(r"app_title\s*=\s*['\"]Raven Chat Bridge['\"]", content)
    assert not any(Path(p).parent == Path("raven_chat_bridge") for p in ["raven_chat_bridge"])


def test_git_archive_preserves_internal_links_and_canonical_content(tmp_path):
    repo, tree = source_tree(tmp_path)
    archive = tmp_path / "source.tar"
    subprocess.run(["git", "-C", str(repo), "archive", "--format=tar", "--output", str(archive), tree], check=True)
    extracted = tmp_path / "extracted"
    extracted.mkdir()
    with tarfile.open(archive) as tar:
        # Own synthetic Git archive only; links intentionally remain inside root.
        tar.extractall(extracted, filter="data")
    for name in tracked_children():
        link = extracted / "raven_chat_bridge" / name
        assert link.is_symlink() and link.resolve(strict=True).is_relative_to(extracted)
    for source in (ROOT / PACKAGE).rglob("*.py"):
        relative = source.relative_to(ROOT / PACKAGE)
        assert (extracted / "raven_chat_bridge" / relative).read_bytes() == source.read_bytes()


def test_nested_bootstrap_copy_stays_self_contained(tmp_path):
    nested = tmp_path / "nested"
    shutil.copytree(ROOT / PACKAGE, nested)
    assert not any(p.is_symlink() for p in nested.rglob("*"))
    assert (nested / "hooks.py").read_bytes() == (ROOT / PACKAGE / "hooks.py").read_bytes()
    assert (nested / "patches.txt").is_file()
