"""Press receives direct physical Git entries, preserved through Git archive."""
import re
import subprocess
import tarfile
from pathlib import Path

from tools.release.export_app_repo import export_app, verify_export

ROOT = Path(__file__).resolve().parents[3]


def git(root, *args):
    return subprocess.check_output(['git', '-C', str(root), *args], text=True).strip()


def test_press_git_discovery_and_archive_see_physical_hooks_and_patches(tmp_path):
    app = tmp_path / 'app'
    revision = export_app(ROOT, app, worktree=True)
    git(app, 'init', '--quiet')
    git(app, 'add', '.')
    tree = git(app, 'write-tree')
    entries = git(app, 'ls-tree', '-r', tree).splitlines()
    assert all(not entry.startswith('120000 ') for entry in entries)
    paths = {entry.split('\t')[1] for entry in entries}
    assert {'raven_chat_bridge/hooks.py', 'raven_chat_bridge/patches.txt', 'raven_chat_bridge/modules.txt'} <= paths
    assert re.search(r'app_title\s*=\s*[\'\"]Raven Chat Bridge[\'\"]', (app / 'raven_chat_bridge/hooks.py').read_text())
    assert not any(path.startswith(('scr/', 'infrastructure/', 'bridge/')) for path in paths)
    archive = tmp_path / 'app.tar'
    subprocess.run(['git', '-C', str(app), 'archive', '--format=tar', '--output', str(archive), tree], check=True)
    # Verification runs on the extracted application only, without its Git metadata.
    extracted = tmp_path / 'extracted'
    extracted.mkdir()
    with tarfile.open(archive) as tar:
        assert all(member.isfile() or member.isdir() for member in tar)
        tar.extractall(extracted, filter='data')
    assert verify_export(extracted)['tree_sha256'] == revision['tree_sha256']


def test_legacy_root_links_are_retained_but_not_export_inputs(tmp_path):
    # Removal is a Press-source cutover step, not part of WP7.
    assert (ROOT / 'infrastructure/frappe_raven_chat_bridge').is_symlink()
    assert (ROOT / 'raven_chat_bridge/hooks.py').is_symlink()
    app = tmp_path / 'app'
    export_app(ROOT, app, worktree=True)
    assert (app / 'raven_chat_bridge/hooks.py').is_file()
    assert not any(path.is_symlink() for path in app.rglob('*'))
